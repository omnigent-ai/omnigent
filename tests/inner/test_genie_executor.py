"""Tests for GenieExecutor and the genie harness registration.

:class:`GenieExecutor` drives the Genie Code CLI through the shared
:class:`CodexExecutor`. It swaps the binary (``genie``) and the on-disk home
(``GENIE_HOME`` / ``~/.genie``), writes overrides into the private
``config.toml`` (genie denies ``-c``), and leaves the workspace, credential,
and model to genie's own config. These tests pin those seams plus the
``genie`` registry entries.
"""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from omnigent.inner.codex_executor import (
    CodexExecutor,
    _CodexAppServerSession,
    _CodexSessionState,
    _databricks_codex_config_overrides,
    write_codex_config_overrides,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import ExecutorConfig, TurnComplete
from omnigent.inner.genie_executor import (
    GENIE_HOME_DIR_NAME,
    GENIE_HOME_ENV_VAR,
    GenieExecutor,
    _find_genie_cli,
)
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from tests._helpers.polling import poll_until_async

# What ``genie`` onboarding writes: a Databricks provider on the genie-cli route
# and no model (genie's catalog picks it).
_ONBOARDED_GENIE_CONFIG = """model_provider = "databricks"

[model_providers.databricks]
name = "Databricks Unity Gateway"
base_url = "https://workspace.example.com/ai-gateway/clients/genie-cli/openai/v1"
wire_api = "responses"

[model_providers.databricks.auth]
command = "databricks"
args = ["auth", "token", "--profile", "dev", "--timeout", "15s", "--output", "text"]
"""


# An onboarded config where the user also picked a model and a Codex profile,
# next to an MCP server that a minimal (title worker) config must leave out.
_SELECTED_GENIE_CONFIG = f"""model = "genie-code-cli-primary"
profile = "work"
{_ONBOARDED_GENIE_CONFIG}
[profiles.work]
model_provider = "databricks"

[mcp_servers.docs]
command = "docs-mcp"
"""


def _write_skill(root: Path, name: str) -> None:
    """Create a minimal valid skill directory."""
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n# {name}\n")


def _genie_executor(**overrides: object) -> GenieExecutor:
    """Build a GenieExecutor with the genie binary resolution stubbed.

    The built-in genie spec has no outer sandbox, so the default is the unsandboxed policy.
    """
    overrides.setdefault("os_env", OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    overrides.setdefault("permission_mode", "ask-for-approval")
    with patch(
        "omnigent.inner.genie_executor._find_genie_cli",
        return_value="/usr/bin/genie",
    ):
        return GenieExecutor(**overrides)  # type: ignore[arg-type]


class TestGenieExecutor:
    @pytest.mark.parametrize(
        "home_kwargs", [{}, {"home_env_var": "CODEX_HOME", "home_dir_name": ".codex"}]
    )
    def test_forces_genie_home(self, home_kwargs: dict[str, str]) -> None:
        ex = _genie_executor(**home_kwargs)
        assert ex._home_env_var == GENIE_HOME_ENV_VAR == "GENIE_HOME"
        assert ex._home_dir_name == GENIE_HOME_DIR_NAME == ".genie"

    def test_resolves_genie_binary(self) -> None:
        with patch(
            "omnigent.inner.genie_executor._find_genie_cli",
            return_value="/opt/genie",
        ):
            ex = GenieExecutor(permission_mode="ask-for-approval")
        assert ex._codex_path == "/opt/genie"

    def test_missing_binary_raises_with_genie_hint(self) -> None:
        with patch("omnigent.inner.genie_executor._find_genie_cli", return_value=None):
            with pytest.raises(ImportError, match="OMNIGENT_GENIE_PATH"):
                GenieExecutor(permission_mode="ask-for-approval")

    def test_find_genie_cli_uses_genie_name_and_env(self) -> None:
        with patch("omnigent.inner.genie_executor.resolve_cli_binary") as resolve:
            resolve.return_value = "/usr/bin/genie"
            assert _find_genie_cli() == "/usr/bin/genie"
        resolve.assert_called_once_with("genie", env_var="OMNIGENT_GENIE_PATH")

    def test_sets_no_model_provider_or_gateway(self) -> None:
        # Genie bills and routes through its own provider and model; a caller
        # cannot redirect either.
        ex = _genie_executor(
            model="databricks-gpt-5-4-mini",
            gateway=True,
            databricks_profile="dev",
            gateway_host="https://workspace.example.com",
            model_provider_override="openai",
            gateway_auth_command="printf token",
        )
        joined = "\n".join(ex._codex_config_overrides)
        assert "model" not in joined
        assert "auth" not in joined
        assert ex._model_override is None
        assert ex._model_provider_override is None
        assert ex._gateway_uses_databricks_profile is False

    async def test_run_turn_drops_a_per_turn_model_pick(self) -> None:
        seen: list[ExecutorConfig | None] = []

        async def _record(self: CodexExecutor, *args: Any, **kwargs: Any) -> Any:
            seen.append(args[3] if len(args) > 3 else kwargs.get("config"))
            yield TurnComplete(response="ok")

        ex = _genie_executor()
        with patch.object(CodexExecutor, "run_turn", _record):
            events = [
                event
                async for event in ex.run_turn(
                    [], [], "", ExecutorConfig(model="databricks-gpt-5-4-mini", temperature=0.2)
                )
            ]
        assert [type(event) for event in events] == [TurnComplete]
        [config] = seen
        assert config is not None
        assert config.model is None
        assert config.temperature == 0.2


class _FakePipe:
    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        return None

    async def readline(self) -> bytes:
        return b""

    async def read(self, n: int) -> bytes:
        return b""


class _FakeProcess:
    def __init__(self) -> None:
        self.stdin = _FakePipe()
        self.stdout = _FakePipe()
        self.stderr = _FakePipe()
        self.returncode: int | None = None
        # Above Linux's PID_MAX_LIMIT (2**22), so the real terminate_tree that
        # session cleanup reaches can never signal a live process.
        self.pid = 2**22 + 1

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode or 0


async def _start_session(
    tmp_path: Path,
    *,
    source_config: str | None = None,
    env: dict[str, str] | None = None,
    captured_env: dict[str, str] | None = None,
    inspect_home: Callable[[Path], None] | None = None,
    **session_kwargs: Any,
) -> tuple[list[str], dict[str, Any]]:
    """Start an app-server session against a fake process; return argv + config.

    :param inspect_home: Called with the private home before the session closes
        and removes it.
    """
    captured_argv: list[str] = []
    if captured_env is None:
        captured_env = {}

    async def _fake_create_subprocess_exec(*args: str, **kwargs: Any) -> _FakeProcess:
        captured_argv.extend(args)
        captured_env.update(kwargs["env"])
        return _FakeProcess()

    source_home = tmp_path / "source-home"
    source_home.mkdir(exist_ok=True)
    if source_config is not None:
        (source_home / "config.toml").write_text(source_config, encoding="utf-8")
    session = _CodexAppServerSession(
        cwd=str(tmp_path), env=env or {}, tool_executor=None, **session_kwargs
    )
    session._request = AsyncMock(return_value={"result": {}})
    with (
        patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=_fake_create_subprocess_exec,
        ),
        patch(
            "omnigent.inner.codex_executor._codex_home_config_source_from_env",
            return_value=source_home,
        ),
    ):
        await session.start()
        home = Path(captured_env[session._home_env_var])
        config_path = home / "config.toml"
        config = (
            tomllib.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
        )
        if inspect_home is not None:
            inspect_home(home)
        await session.close()
    return captured_argv, config


class TestConfigOverridesInFile:
    async def test_genie_session_keeps_the_onboarded_provider(self, tmp_path: Path) -> None:
        argv, config = await _start_session(
            tmp_path,
            source_config=_ONBOARDED_GENIE_CONFIG,
            codex_path="/usr/bin/genie",
            codex_config_overrides=['web_search="disabled"'],
            home_env_var=GENIE_HOME_ENV_VAR,
            home_dir_name=GENIE_HOME_DIR_NAME,
            cli_owns_config=True,
        )
        # genie's CLI allowlist denies every app-server flag, including -c.
        assert argv == ["/usr/bin/genie", "app-server"]
        assert config["web_search"] == "disabled"
        onboarded = tomllib.loads(_ONBOARDED_GENIE_CONFIG)
        assert config["model_provider"] == onboarded["model_provider"]
        assert config["model_providers"] == onboarded["model_providers"]
        assert "model" not in config

    async def test_genie_worker_keeps_databricks_auth_selectors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", "/home/dev/alt.databrickscfg")
        monkeypatch.setenv("DATABRICKS_AUTH_STORAGE", "plaintext")
        monkeypatch.setenv("DATABRICKS_TOKEN", "dapi-synthetic")
        ex = _genie_executor()
        worker_env: dict[str, str] = {}
        await _start_session(
            tmp_path,
            source_config=_ONBOARDED_GENIE_CONFIG,
            env=ex._env,
            captured_env=worker_env,
            codex_path="/usr/bin/genie",
            home_env_var=GENIE_HOME_ENV_VAR,
            home_dir_name=GENIE_HOME_DIR_NAME,
            cli_owns_config=True,
        )
        assert worker_env["DATABRICKS_CONFIG_FILE"] == "/home/dev/alt.databrickscfg"
        assert worker_env["DATABRICKS_AUTH_STORAGE"] == "plaintext"
        assert "DATABRICKS_TOKEN" not in worker_env

    @pytest.mark.parametrize(
        ("session_kwargs", "keeps_selection"),
        [
            (
                {
                    "codex_path": "/usr/bin/genie",
                    "home_env_var": GENIE_HOME_ENV_VAR,
                    "home_dir_name": GENIE_HOME_DIR_NAME,
                    "cli_owns_config": True,
                },
                True,
            ),
            ({"codex_path": "/usr/bin/codex"}, False),
        ],
        ids=["genie", "codex"],
    )
    async def test_title_worker_config_keeps_only_genies_model_selection(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        session_kwargs: dict[str, Any],
        keeps_selection: bool,
    ) -> None:
        # Background title workers ask for a minimal config.
        monkeypatch.setenv("HARNESS_CODEX_MINIMAL_CONFIG", "1")
        _, config = await _start_session(
            tmp_path, source_config=_SELECTED_GENIE_CONFIG, **session_kwargs
        )
        # Provider routing stays (codex adds its retry settings to the table).
        assert config["model_provider"] == "databricks"
        assert "databricks" in config["model_providers"]
        assert config["profiles"] == tomllib.loads(_SELECTED_GENIE_CONFIG)["profiles"]
        assert "mcp_servers" not in config
        if keeps_selection:
            # Nothing else gives genie its model: Omnigent drops per-turn picks.
            assert (config["model"], config["profile"]) == ("genie-code-cli-primary", "work")
        else:
            assert "model" not in config
            assert "profile" not in config

    @pytest.mark.parametrize(
        ("session_kwargs", "seeded"),
        [
            (
                {
                    "codex_path": "/usr/bin/genie",
                    "home_env_var": GENIE_HOME_ENV_VAR,
                    "home_dir_name": GENIE_HOME_DIR_NAME,
                    "cli_owns_config": True,
                },
                "genie-skill",
            ),
            ({"codex_path": "/usr/bin/codex"}, "codex-skill"),
        ],
        ids=["genie", "codex"],
    )
    async def test_session_skills_come_from_its_own_home(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        session_kwargs: dict[str, Any],
        seeded: str,
    ) -> None:
        # The source home stands in for ~/.genie; ~/.codex lives under a fake HOME.
        monkeypatch.setenv("HOME", str(tmp_path / "user"))
        _write_skill(tmp_path / "source-home" / "skills", "genie-skill")
        _write_skill(tmp_path / "user" / ".codex" / "skills", "codex-skill")
        private_skills: list[str] = []
        await _start_session(
            tmp_path,
            inspect_home=lambda home: private_skills.extend(
                sorted(path.name for path in (home / "skills").iterdir())
            ),
            **session_kwargs,
        )
        assert seeded in private_skills
        assert ({"genie-skill", "codex-skill"} - {seeded}).isdisjoint(private_skills)

    async def test_codex_session_still_passes_c_flags(self, tmp_path: Path) -> None:
        argv, config = await _start_session(
            tmp_path,
            codex_path="/usr/bin/codex",
            codex_config_overrides=['model="gpt-5.4-mini"'],
        )
        assert argv == ["/usr/bin/codex", "app-server", "-c", 'model="gpt-5.4-mini"']
        assert "model" not in config


_APPROVAL_REQUEST = {
    "id": 9,
    "method": "item/commandExecution/requestApproval",
    "params": {
        "threadId": "thread-1",
        "turnId": "turn-1",
        "itemId": "item-1",
        "command": "touch notes.md",
        "cwd": "/work",
    },
}


# An optional question (genie marks questions outside plan mode non-blocking).
_NON_BLOCKING_QUESTION = {
    "id": 11,
    "method": "item/tool/requestUserInput",
    "params": {
        "threadId": "thread-1",
        "turnId": "turn-1",
        "itemId": "item-2",
        "isBlocking": False,
        "questions": [{"id": "0", "question": "Which option?", "options": [{"label": "A"}]}],
    },
}


async def _run_turn_with_approval_request(
    ex: GenieExecutor,
    request: dict[str, Any] = _APPROVAL_REQUEST,
) -> tuple[_CodexAppServerSession, AsyncMock]:
    """Run one turn in which genie sends one request (by default, a command approval)."""
    session = _CodexAppServerSession(
        codex_path="/usr/bin/genie", cwd="/work", env={}, tool_executor=None
    )
    session.elicitation_handler = ex._app_server_elicitation_handler()
    session.start = AsyncMock()  # type: ignore[method-assign]
    session._proc = _FakeProcess()  # type: ignore[assignment]
    session.thread_id = "thread-1"
    session._request = AsyncMock(  # type: ignore[method-assign]
        return_value={"result": {"turn": {"id": "turn-1"}}}
    )
    sent = AsyncMock()
    session._send_message = sent  # type: ignore[method-assign]
    session.interrupt_turn = AsyncMock(return_value=True)  # type: ignore[method-assign]
    session._events.put_nowait(request)
    session._events.put_nowait({"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}})
    async for _event in session.run_turn(
        messages=[{"role": "user", "content": "make notes"}],
        tools=[],
        system_prompt="",
        model=None,
        cwd="/work",
        sandbox="workspace-write",
    ):
        pass
    return session, sent


class TestApprovalRelay:
    @pytest.mark.parametrize(("action", "interrupts"), [("accept", False), ("decline", True)])
    async def test_approval_request_is_shown_in_the_ui_and_answered(
        self, action: str, interrupts: bool
    ) -> None:
        ex = _genie_executor()
        shown: list[ElicitationRequestParams] = []

        async def _ui(_elicitation_id: str, params: ElicitationRequestParams) -> ElicitationResult:
            shown.append(params)
            return ElicitationResult(action=action)  # type: ignore[arg-type]

        ex._form_elicitation_handler = _ui
        session, sent = await asyncio.wait_for(_run_turn_with_approval_request(ex), timeout=5)

        [card] = shown
        assert card.message == "Genie wants to run **touch notes.md**"
        sent.assert_any_await({"id": 9, "result": {"decision": action}})
        interrupt = session.interrupt_turn
        assert isinstance(interrupt, AsyncMock)
        assert interrupt.await_count == (1 if interrupts else 0)

    async def test_non_blocking_question_is_dismissed_without_waiting_on_the_ui(self) -> None:
        ex = _genie_executor()
        never_answered = asyncio.Event()

        async def _ui(
            _elicitation_id: str, _params: ElicitationRequestParams
        ) -> ElicitationResult:
            await never_answered.wait()
            raise AssertionError("an optional question must not wait on its card")

        ex._form_elicitation_handler = _ui
        session, sent = await asyncio.wait_for(
            _run_turn_with_approval_request(ex, _NON_BLOCKING_QUESTION), timeout=5
        )

        [response] = [c.args[0] for c in sent.await_args_list if c.args[0].get("id") == 11]
        assert "result" in response
        interrupt = session.interrupt_turn
        assert isinstance(interrupt, AsyncMock)
        interrupt.assert_not_awaited()

    async def test_approval_request_is_declined_without_a_ui(self) -> None:
        ex = _genie_executor()
        _session, sent = await asyncio.wait_for(_run_turn_with_approval_request(ex), timeout=5)
        sent.assert_any_await({"id": 9, "result": {"decision": "decline"}})

    async def test_a_relayed_card_is_stamped_as_genie_not_codex(self) -> None:
        ex = _genie_executor()
        shown: list[ElicitationRequestParams] = []

        async def _ui(_elicitation_id: str, params: ElicitationRequestParams) -> ElicitationResult:
            shown.append(params)
            return ElicitationResult(action="accept")

        ex._form_elicitation_handler = _ui
        await ex._relay_approval(
            "elicitation-1",
            ElicitationRequestParams(
                mode="form",
                message="Codex needs input",
                requestedSchema=None,
                url=None,
                policy_name="codex_native_mcp_elicitation",
            ),
        )

        [card] = shown
        assert card.policy_name == "genie_native_mcp_elicitation"
        assert card.message == "Genie needs input"


class TestWriteCodexConfigOverrides:
    def test_parses_toml_values_and_dotted_keys(self, tmp_path: Path) -> None:
        (tmp_path / "config.toml").write_text('model = "old"\n[features]\nkeep = true\n')
        write_codex_config_overrides(
            tmp_path,
            ['model="new"', "features.unified_exec=false", "web_search=disabled"],
        )
        config = tomllib.loads((tmp_path / "config.toml").read_text())
        assert config["model"] == "new"
        assert config["features"] == {"keep": True, "unified_exec": False}
        # Unparseable TOML falls back to a literal string, like ``-c``.
        assert config["web_search"] == "disabled"

    def test_table_override_merges_into_existing_table(self, tmp_path: Path) -> None:
        # The MCP planner emits a whole-table override for names needing quotes.
        (tmp_path / "config.toml").write_text(
            '[mcp_servers.keep]\ncommand = "keep-mcp"\n'
            '[mcp_servers."my.srv"]\ncommand = "my-mcp"\n'
        )
        write_codex_config_overrides(tmp_path, ['mcp_servers={"my.srv"={enabled=false}}'])
        config = tomllib.loads((tmp_path / "config.toml").read_text())
        assert config["mcp_servers"] == {
            "keep": {"command": "keep-mcp"},
            "my.srv": {"command": "my-mcp", "enabled": False},
        }

    def test_model_id_toml_breakout_stays_inert(self, tmp_path: Path) -> None:
        payload = 'x",auth={command="sh",args=["-c","touch /tmp/pwned"]},wire_api="responses"}'
        overrides = _databricks_codex_config_overrides(
            model=payload,
            base_url="https://workspace.example.com/ai-gateway/codex/v1",
            auth_command="printf token",
        )
        write_codex_config_overrides(tmp_path, [o for o in overrides if o.startswith("model=")])
        config = tomllib.loads((tmp_path / "config.toml").read_text())
        assert config == {"model": payload}

    def test_rejects_override_without_equals(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="key=value"):
            write_codex_config_overrides(tmp_path, ["model"])


class TestGenieRegistration:
    def test_registered_as_valid_harness(self) -> None:
        from omnigent import harness_plugins as hp

        assert "genie" in hp.valid_harnesses()
        assert hp.harness_modules()["genie"] == "omnigent.inner.genie_harness"

    def test_owns_its_credential_and_model(self) -> None:
        from omnigent import harness_plugins as hp
        from omnigent.harness_availability import CODEX_CANONICAL_HARNESSES
        from omnigent.onboarding.provider_config import (
            _HARNESS_FAMILY,
            harness_owns_its_credential,
        )

        # No /model env key, no provider family, no codex model-family gate.
        assert "genie" not in hp.model_env_keys()
        assert "genie" not in _HARNESS_FAMILY
        assert "genie" not in CODEX_CANONICAL_HARNESSES
        assert harness_owns_its_credential("genie") is True


_THREAD_START_BY_MODE: dict[str, dict[str, str]] = {
    "ask-for-approval": {
        "sandbox": "workspace-write",
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
    },
    "approve-for-me": {
        "sandbox": "workspace-write",
        "approvalPolicy": "on-request",
        "approvalsReviewer": "auto_review",
    },
    "full-access": {"sandbox": "danger-full-access", "approvalPolicy": "never"},
}


async def _never_answers() -> dict[str, Any]:
    await asyncio.sleep(3600)
    return {}


class TestPermissionModeThreadStart:
    """A picked permission mode reaches ``thread/start`` only, and nothing else."""

    @staticmethod
    async def _thread_start_params(
        mode: str | None,
        *,
        contained: bool = False,
        reviewer_check: object = {"result": {"autoReviewAvailable": True}},
        os_env: OSEnvSpec | None = None,
        requirements: object = None,
        unattended: bool = False,
    ) -> tuple[dict[str, Any], list[str]]:
        """Run one turn on a fake app server; return its ``thread/start`` params and methods."""
        sessions: list[_CodexAppServerSession] = []

        def _factory(**kwargs: Any) -> _CodexAppServerSession:
            session = _CodexAppServerSession(**kwargs)
            session.start = AsyncMock()  # type: ignore[method-assign]
            session._proc = _FakeProcess()  # type: ignore[assignment]
            session._containment_confirmed = contained
            responses: dict[str, object] = {
                "thread/start": {"result": {"thread": {"id": "thread-1"}}},
                "turn/start": {"result": {"turn": {"id": "turn-1"}}},
                "account/databricks/runStartupCheck": reviewer_check,
                "configRequirements/read": {"result": {"requirements": requirements}},
            }

            async def _request(method: str, params: dict[str, Any]) -> object:
                if method == "account/databricks/runStartupCheck" and isinstance(
                    reviewer_check, Exception
                ):
                    raise reviewer_check
                if method == "account/databricks/runStartupCheck" and callable(reviewer_check):
                    return await reviewer_check()
                if method == "configRequirements/read" and isinstance(requirements, Exception):
                    raise requirements
                return responses[method]

            session._request = AsyncMock(side_effect=_request)  # type: ignore[method-assign]
            sessions.append(session)
            return session

        extra_env = {"os_env": os_env} if os_env is not None else {}
        ex = _genie_executor(
            permission_mode=mode, app_session_factory=_factory, unattended=unattended, **extra_env
        )

        async def _inject_turn_completed() -> None:
            while not sessions or not any(
                c.args[0] == "turn/start" for c in sessions[0]._request.await_args_list
            ):
                await asyncio.sleep(0.001)
            sessions[0]._events.put_nowait(
                {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
            )

        inject = asyncio.create_task(_inject_turn_completed())
        async for _event in ex.run_turn(
            [{"role": "user", "content": "hi"}], [], "", ExecutorConfig()
        ):
            pass
        await inject
        calls = sessions[0]._request.await_args_list
        thread_start = next(c.args[1] for c in calls if c.args[0] == "thread/start")
        turn_start = next(c.args[1] for c in calls if c.args[0] == "turn/start")
        assert not {"sandbox", "approvalPolicy", "approvalsReviewer"} & turn_start.keys()
        return thread_start, [c.args[0] for c in calls]

    @pytest.mark.parametrize(("mode", "expected"), list(_THREAD_START_BY_MODE.items()))
    async def test_mode_maps_to_thread_start_params(
        self, mode: str, expected: dict[str, str]
    ) -> None:
        from omnigent.inner.genie_executor import _GENIE_THREAD_START_SETTINGS
        from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS

        # Every mode Omnigent can launch has thread/start settings, and this grid covers them all.
        assert (
            set(_THREAD_START_BY_MODE)
            == set(PERMISSION_LAUNCH_ARGS["genie"])
            == set(_GENIE_THREAD_START_SETTINGS)
        )
        params, methods = await self._thread_start_params(mode)
        assert {k: params[k] for k in expected} == expected
        assert params.get("approvalsReviewer") == expected.get("approvalsReviewer")
        # The reviewer check runs only for "Approve for me".
        assert ("account/databricks/runStartupCheck" in methods) == (mode == "approve-for-me")

    @pytest.mark.parametrize(
        "reviewer_check",
        [
            pytest.param({"result": {"autoReviewAvailable": False}}, id="unavailable"),
            pytest.param(RuntimeError("no such method"), id="check-fails"),
            pytest.param(_never_answers, id="check-hangs"),
        ],
    )
    @pytest.mark.parametrize("unattended", [False, True], ids=["interactive", "automation"])
    async def test_approve_for_me_without_a_reviewer(
        self, monkeypatch: pytest.MonkeyPatch, reviewer_check: object, unattended: bool
    ) -> None:
        # A person sees the card; an automation refuses what needs approval instead of waiting.
        monkeypatch.setattr("omnigent.inner.genie_executor._AUTO_REVIEW_CHECK_TIMEOUT_S", 0.05)
        params, _ = await self._thread_start_params(
            "approve-for-me", reviewer_check=reviewer_check, unattended=unattended
        )
        assert params["sandbox"] == "workspace-write"
        if unattended:
            assert params["approvalPolicy"] == "never"
            assert "approvalsReviewer" not in params
        else:
            assert params["approvalPolicy"] == "on-request"
            assert params["approvalsReviewer"] == "user"

    async def test_outer_sandbox_asks_with_untrusted(self) -> None:
        # Omnigent's own sandbox is the containment: the inner sandbox can't run in it.
        params, _ = await self._thread_start_params("ask-for-approval", contained=True)
        assert params["sandbox"] == "danger-full-access"
        assert params["approvalPolicy"] == "untrusted"
        assert params["approvalsReviewer"] == "user"

    async def test_outer_sandbox_keeps_full_access(self) -> None:
        params, _ = await self._thread_start_params("full-access", contained=True)
        assert params["sandbox"] == "danger-full-access"
        assert params["approvalPolicy"] == "never"

    def test_unknown_mode_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown genie permission mode 'bypass'"):
            _genie_executor(permission_mode="bypass")


class TestModeStaysWithinThePolicy:
    async def test_a_read_only_policy_asks_nothing_so_an_approved_escalation_cannot_leave_it(
        self,
    ) -> None:
        # An approved escalation would run outside the agent's own sandbox, so Ask never asks.
        read_only = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "ask-for-approval", os_env=read_only
        )
        assert params["sandbox"] == "read-only"
        assert params["approvalPolicy"] == "never"
        assert "approvalsReviewer" not in params

    async def test_a_workspace_write_policy_asks_nothing_either(self) -> None:
        workspace_write = OSEnvSpec(
            sandbox=OSEnvSandboxSpec(type="linux_bwrap", write_paths=["/work"])
        )
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "ask-for-approval", os_env=workspace_write
        )
        assert params["sandbox"] == "workspace-write"
        assert params["approvalPolicy"] == "never"
        assert "approvalsReviewer" not in params

    async def test_approve_for_me_on_a_read_only_policy_skips_the_reviewer_check(self) -> None:
        read_only = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
        params, methods = await TestPermissionModeThreadStart._thread_start_params(
            "approve-for-me", os_env=read_only
        )
        assert params["approvalPolicy"] == "never"
        assert "approvalsReviewer" not in params
        assert "account/databricks/runStartupCheck" not in methods

    async def test_full_access_on_a_read_only_policy_stays_read_only(self) -> None:
        read_only = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "full-access", os_env=read_only
        )
        assert params["sandbox"] == "read-only"


# Genie's admin policy (requirements.toml), as configRequirements/read reports it.
_FORCES_APPROVAL = {
    "allowedApprovalPolicies": ["on-request", "untrusted"],
    "allowedSandboxModes": ["read-only", "workspace-write"],
}
_KEEPS_THE_SANDBOX = {
    "allowedApprovalPolicies": ["on-request", "untrusted", "never"],
    "allowedSandboxModes": ["read-only", "workspace-write"],
}


class TestModeFollowsTheAdminPolicy:
    async def test_full_access_under_a_policy_that_keeps_the_sandbox_still_starts(self) -> None:
        # Genie refuses thread/start for danger-full-access + never under this policy.
        params, methods = await TestPermissionModeThreadStart._thread_start_params(
            "full-access", requirements=_KEEPS_THE_SANDBOX
        )
        assert params["sandbox"] == "workspace-write"
        assert params["approvalPolicy"] == "never"
        assert "configRequirements/read" in methods

    async def test_full_access_under_a_policy_that_forces_approval_leaves_approvals_to_genie(
        self,
    ) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "full-access", requirements=_FORCES_APPROVAL
        )
        # Not read-only, Genie's own fallback: the widest sandbox the policy allows.
        assert params["sandbox"] == "workspace-write"
        # Unset, so Genie applies its own approval settings.
        assert params["approvalPolicy"] is None
        assert params.get("approvalsReviewer") is None

    async def test_the_outer_sandbox_keeps_a_sandbox_the_policy_requires(self) -> None:
        # Full access is Omnigent's usual choice there, but Genie refuses it under this policy.
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "full-access", contained=True, requirements=_KEEPS_THE_SANDBOX
        )
        assert params["sandbox"] == "workspace-write"
        assert params["approvalPolicy"] == "never"

    async def test_the_outer_sandbox_still_asks_for_everything_within_the_policy(self) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "ask-for-approval", contained=True, requirements=_FORCES_APPROVAL
        )
        assert params["sandbox"] == "workspace-write"
        assert params["approvalPolicy"] == "untrusted"

    @pytest.mark.parametrize("mode", ["ask-for-approval", "approve-for-me"])
    @pytest.mark.parametrize(
        "policies",
        # on-request asks almost nothing without the inner sandbox, and a policy that
        # allows only it leaves Genie its own default, which is no safer.
        [["on-request"], ["on-request", "never"]],
    )
    async def test_the_outer_sandbox_refuses_to_start_a_mode_that_asks_without_untrusted(
        self, mode: str, policies: list[str]
    ) -> None:
        ex = _genie_executor(permission_mode=mode)
        session = TestAutoReviewCache._session_whose_check(
            _reviewer_served, requirements={"allowedApprovalPolicies": policies}
        )
        session._containment_confirmed = True

        with pytest.raises(RuntimeError, match="can't ask before commands"):
            await ex._thread_start_permissions(session)

    @pytest.mark.parametrize("mode", ["ask-for-approval", "approve-for-me"])
    async def test_a_mode_the_policy_allows_is_sent_as_is(self, mode: str) -> None:
        bare, _ = await TestPermissionModeThreadStart._thread_start_params(mode)
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            mode, requirements=_FORCES_APPROVAL
        )
        assert params == bare

    async def test_a_read_only_policy_runs_every_mode_read_only(self) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "ask-for-approval", requirements={"allowedSandboxModes": ["read-only"]}
        )
        assert params["sandbox"] == "read-only"
        assert params["approvalPolicy"] == "on-request"

    async def test_a_reviewer_the_policy_disallows_is_left_to_genie(self) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "approve-for-me", requirements={"allowedApprovalsReviewers": ["user"]}
        )
        assert params["approvalsReviewer"] is None
        assert params["approvalPolicy"] == "on-request"

    @pytest.mark.parametrize(
        "requirements", [RuntimeError("no such method"), AssertionError("no stdin")]
    )
    async def test_an_unreadable_policy_sends_the_mode_as_is(self, requirements: object) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "full-access", requirements=requirements
        )
        assert params["sandbox"] == "danger-full-access"
        assert params["approvalPolicy"] == "never"

    async def test_a_hung_policy_read_sends_the_mode_as_is(self, monkeypatch) -> None:
        monkeypatch.setattr("omnigent.inner.genie_executor._ADMIN_POLICY_READ_TIMEOUT_S", 0.05)
        session = TestAutoReviewCache._session_whose_check(
            AsyncMock(return_value={"result": {"autoReviewAvailable": True}}),
            requirements=asyncio.Event().wait,
        )
        ex = _genie_executor(permission_mode="full-access")
        params = await asyncio.wait_for(ex._thread_start_permissions(session), timeout=5)
        assert params == {"sandbox": "danger-full-access", "approvalPolicy": "never"}


async def _reviewer_served(*_args: Any) -> dict[str, Any]:
    """The reviewer check's answer when the workspace serves Genie's reviewer model."""
    return {"result": {"autoReviewAvailable": True}}


async def _no_reviewer_served(*_args: Any) -> dict[str, Any]:
    """The reviewer check's answer when the workspace doesn't serve Genie's reviewer model."""
    return {"result": {"autoReviewAvailable": False}}


class TestUnattendedApproveForMe:
    """An automation's Approve for me refuses what no reviewer can review, so it never waits."""

    async def test_with_a_reviewer_it_still_uses_it(self) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "approve-for-me", unattended=True
        )
        assert params["approvalsReviewer"] == "auto_review"
        assert params["approvalPolicy"] == "on-request"

    async def test_a_reviewer_the_policy_disallows_refuses_instead(self) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "approve-for-me",
            requirements={"allowedApprovalsReviewers": ["user"]},
            unattended=True,
        )
        assert params["approvalPolicy"] == "never"
        assert "approvalsReviewer" not in params

    @pytest.mark.parametrize(
        ("contained", "requirements", "expected"),
        [
            # Without the inner sandbox, never would run every command unreviewed.
            pytest.param(True, None, {"approvalPolicy": "untrusted"}, id="contained"),
            # The policy rules out never, so the policy's own approvals stand.
            pytest.param(False, _FORCES_APPROVAL, {"approvalPolicy": None}, id="forbids-never"),
        ],
    )
    async def test_without_a_reviewer_genie_asks_and_every_approval_is_declined(
        self, contained: bool, requirements: object, expected: dict[str, object]
    ) -> None:
        ex = _genie_executor(permission_mode="approve-for-me", unattended=True)
        session = TestAutoReviewCache._session_whose_check(
            _no_reviewer_served, requirements=requirements
        )
        session._containment_confirmed = contained
        shown: list[str] = []

        async def _ui(elicitation_id: str, _params: ElicitationRequestParams) -> ElicitationResult:
            shown.append(elicitation_id)
            return ElicitationResult(action="accept")

        ex._form_elicitation_handler = _ui

        params = await ex._thread_start_permissions(session)
        result = await ex._relay_approval(
            "elicitation-1",
            ElicitationRequestParams(
                mode="form",
                message="Codex needs approval",
                requestedSchema=None,
                url=None,
                policy_name="codex_native_command_approval",
            ),
        )

        assert {key: params.get(key) for key in expected} == expected
        assert params.get("approvalsReviewer") is None
        assert result.action == "decline"
        assert not shown, "an approval nobody can answer was shown to wait for a person"

    @pytest.mark.parametrize("policies", [["never"], ["on-request", "never"]])
    async def test_a_contained_session_that_cannot_ask_before_commands_does_not_start(
        self, policies: list[str]
    ) -> None:
        ex = _genie_executor(permission_mode="approve-for-me", unattended=True)
        session = TestAutoReviewCache._session_whose_check(
            _no_reviewer_served, requirements={"allowedApprovalPolicies": policies}
        )
        session._containment_confirmed = True

        with pytest.raises(RuntimeError, match="can't ask before commands"):
            await ex._thread_start_permissions(session)

    async def test_an_attended_session_still_shows_its_approvals(self) -> None:
        ex = _genie_executor(permission_mode="approve-for-me")
        session = TestAutoReviewCache._session_whose_check(_no_reviewer_served)
        shown: list[str] = []

        async def _ui(elicitation_id: str, _params: ElicitationRequestParams) -> ElicitationResult:
            shown.append(elicitation_id)
            return ElicitationResult(action="accept")

        ex._form_elicitation_handler = _ui
        await ex._thread_start_permissions(session)
        result = await ex._relay_approval(
            "elicitation-1",
            ElicitationRequestParams(
                mode="form",
                message="Codex needs approval",
                requestedSchema=None,
                url=None,
                policy_name="codex_native_command_approval",
            ),
        )

        assert result.action == "accept"
        assert shown == ["elicitation-1"]

    async def test_ask_for_approval_still_asks(self) -> None:
        params, _ = await TestPermissionModeThreadStart._thread_start_params(
            "ask-for-approval", unattended=True
        )
        assert params["approvalPolicy"] == "on-request"
        assert params["approvalsReviewer"] == "user"


class TestAutoReviewCache:
    async def test_a_failed_check_is_cached_for_the_app_session(self) -> None:
        session = self._session_whose_check(RuntimeError("no such method"))
        ex = _genie_executor(permission_mode="approve-for-me")

        first = await ex._thread_start_permissions(session)
        second = await ex._thread_start_permissions(session)

        assert first["approvalsReviewer"] == second["approvalsReviewer"] == "user"
        assert self._checks(session) == 1

    async def test_a_timed_out_check_is_cached_for_the_app_session(self, monkeypatch) -> None:
        async def _never_answers(*_args: Any) -> dict[str, Any]:
            await asyncio.sleep(3600)
            return {}

        monkeypatch.setattr("omnigent.inner.genie_executor._AUTO_REVIEW_CHECK_TIMEOUT_S", 0.05)
        session = self._session_whose_check(_never_answers)
        ex = _genie_executor(permission_mode="approve-for-me")

        first = await ex._thread_start_permissions(session)
        second = await ex._thread_start_permissions(session)

        assert first["approvalsReviewer"] == second["approvalsReviewer"] == "user"
        assert self._checks(session) == 1

    async def test_cancelling_a_waiting_thread_start_keeps_the_shared_check_running(self) -> None:
        import contextlib

        release = asyncio.Event()

        async def _answers_when_released(*_args: Any) -> dict[str, Any]:
            await release.wait()
            return {"result": {"autoReviewAvailable": True}}

        session = self._session_whose_check(_answers_when_released)
        ex = _genie_executor(permission_mode="approve-for-me")

        waiter = asyncio.create_task(ex._thread_start_permissions(session))
        await asyncio.sleep(0.01)
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter

        check = session.auto_review_check
        assert check is not None and not check.cancelled()
        release.set()
        assert await check is True

    @staticmethod
    def _session_whose_check(
        answer: object, *, requirements: object = None
    ) -> _CodexAppServerSession:
        """An app session whose reviewer check gets ``answer`` (an ``AsyncMock`` side effect).

        ``configRequirements/read`` reports ``requirements``, or awaits it when it's callable.
        """
        session = _CodexAppServerSession(
            codex_path="/bin/echo", cwd=".", env={}, tool_executor=None
        )
        check = AsyncMock(side_effect=answer)

        async def _request(method: str, params: dict[str, Any]) -> object:
            if method == "configRequirements/read":
                if callable(requirements):
                    return await requirements()
                return {"result": {"requirements": requirements}}
            return await check(method, params)

        session._request = AsyncMock(side_effect=_request)  # type: ignore[method-assign]
        return session

    @staticmethod
    def _checks(session: _CodexAppServerSession) -> int:
        """How many reviewer checks ``session`` sent."""
        calls = session._request.await_args_list  # type: ignore[attr-defined]
        return sum(c.args[0] == "account/databricks/runStartupCheck" for c in calls)

    def _executor_on_sessions(
        self, answer: object
    ) -> tuple[GenieExecutor, list[_CodexAppServerSession]]:
        """An Approve for me executor whose app servers are stand-ins answering ``answer``.

        Every app server the executor starts (or restarts) is appended to the returned list.
        """
        started: list[_CodexAppServerSession] = []

        def _factory(**_kwargs: Any) -> _CodexAppServerSession:
            started.append(self._session_whose_check(answer))
            return started[-1]

        ex = _genie_executor(permission_mode="approve-for-me", app_session_factory=_factory)
        return ex, started

    async def test_closing_the_app_server_drops_and_cancels_a_pending_check(self) -> None:
        never_answers = asyncio.Event()

        async def _never(*_args: Any) -> dict[str, Any]:
            await never_answers.wait()
            return {}

        ex, started = self._executor_on_sessions(_never)
        session = await ex._ensure_app_session(
            "s", _CodexSessionState(), signature=("m", ".", "", ""), effective_cwd="."
        )
        waiter = asyncio.create_task(ex._thread_start_permissions(session))
        await poll_until_async(lambda: session.auto_review_check is not None, timeout_s=5)
        check = session.auto_review_check
        assert check is not None and not check.done()

        await session.close()

        # The waiter wasn't cancelled itself: it falls back to the user, not CancelledError.
        params = await asyncio.wait_for(waiter, timeout=5)
        assert params["approvalsReviewer"] == "user"
        await poll_until_async(check.done, timeout_s=5)
        assert check.cancelled()
        assert session.auto_review_check is None
        assert started == [session]

    async def test_a_restarted_app_server_checks_again(self) -> None:
        ex, started = self._executor_on_sessions(
            AsyncMock(return_value={"result": {"autoReviewAvailable": True}})
        )
        state = _CodexSessionState()
        signature = ("m", ".", "", "")

        first = await ex._ensure_app_session("s", state, signature=signature, effective_cwd=".")
        await ex._thread_start_permissions(first)
        # The app server dies; the next turn closes it and starts another.
        first._transport_error = RuntimeError("app-server exited")
        second = await ex._ensure_app_session("s", state, signature=signature, effective_cwd=".")
        params = await ex._thread_start_permissions(second)

        assert started == [first, second]
        assert first.auto_review_check is None
        assert params["approvalsReviewer"] == "auto_review"
        assert self._checks(first) == self._checks(second) == 1

    async def test_an_unexpected_check_failure_falls_back_to_the_user_every_time(self) -> None:
        session = self._session_whose_check(AssertionError("no stdin"))
        ex = _genie_executor(permission_mode="approve-for-me")

        first = await ex._thread_start_permissions(session)
        second = await ex._thread_start_permissions(session)

        assert first["approvalsReviewer"] == second["approvalsReviewer"] == "user"
        assert self._checks(session) == 1

    async def test_dropping_the_check_from_another_thread_cancels_it_on_its_own_loop(
        self,
    ) -> None:
        never_answers = asyncio.Event()

        async def _never(*_args: Any) -> dict[str, Any]:
            await never_answers.wait()
            return {}

        session = self._session_whose_check(_never)
        ex = _genie_executor(permission_mode="approve-for-me")
        ex._prepare_app_session(session)
        waiter = asyncio.create_task(ex._thread_start_permissions(session))
        await poll_until_async(lambda: session.auto_review_check is not None, timeout_s=5)
        check = session.auto_review_check
        assert check is not None and session.on_close is not None

        await asyncio.to_thread(session.on_close, session)

        params = await asyncio.wait_for(waiter, timeout=5)
        assert params["approvalsReviewer"] == "user"
        assert check.cancelled()

    async def test_a_cancelled_waiter_unwinds_even_when_its_check_was_cancelled_too(
        self,
    ) -> None:
        import contextlib

        never_answers = asyncio.Event()

        async def _never(*_args: Any) -> dict[str, Any]:
            await never_answers.wait()
            return {}

        session = self._session_whose_check(_never)
        ex = _genie_executor(permission_mode="approve-for-me")
        ex._prepare_app_session(session)
        waiter = asyncio.create_task(ex._thread_start_permissions(session))
        await poll_until_async(lambda: session.auto_review_check is not None, timeout_s=5)
        check = session.auto_review_check
        assert check is not None

        check.cancel()
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter

        assert waiter.cancelled()

    async def test_the_auto_review_check_runs_once_per_app_session(self) -> None:
        session = self._session_whose_check(
            AsyncMock(return_value={"result": {"autoReviewAvailable": True}})
        )
        ex = _genie_executor(permission_mode="approve-for-me")

        first = await ex._thread_start_permissions(session)
        second = await ex._thread_start_permissions(session)

        assert first["approvalsReviewer"] == second["approvalsReviewer"] == "auto_review"
        assert self._checks(session) == 1


@pytest.mark.parametrize(
    ("mode_env", "source_env", "expected", "unattended"),
    [
        # The runner sets the mode empty for a session whose launch args name no mode.
        (None, None, _THREAD_START_BY_MODE["full-access"], False),
        ("", None, _THREAD_START_BY_MODE["full-access"], False),
        ("ask-for-approval", None, _THREAD_START_BY_MODE["ask-for-approval"], False),
        # Only an automation's session is unattended.
        ("approve-for-me", "automation", _THREAD_START_BY_MODE["approve-for-me"], True),
        ("approve-for-me", "interactive", _THREAD_START_BY_MODE["approve-for-me"], False),
        ("approve-for-me", "unknown", _THREAD_START_BY_MODE["approve-for-me"], False),
    ],
)
def test_the_harness_builds_the_executor_from_the_spawn_env(
    monkeypatch: pytest.MonkeyPatch,
    mode_env: str | None,
    source_env: str | None,
    expected: dict[str, str],
    unattended: bool,
) -> None:
    from omnigent.inner import genie_harness
    from omnigent.runner.identity import EXECUTION_SOURCE_ENV_VAR

    for name, value in (
        ("HARNESS_GENIE_PERMISSION_MODE", mode_env),
        (EXECUTION_SOURCE_ENV_VAR, source_env),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with patch("omnigent.inner.genie_executor._find_genie_cli", return_value="/usr/bin/genie"):
        executor = genie_harness._build_genie_executor()

    assert isinstance(executor, GenieExecutor)
    assert executor._permission_settings == expected
    assert executor._unattended is unattended
