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
    _databricks_codex_config_overrides,
    write_codex_config_overrides,
)
from omnigent.inner.executor import ExecutorConfig, TurnComplete
from omnigent.inner.genie_executor import (
    GENIE_HOME_DIR_NAME,
    GENIE_HOME_ENV_VAR,
    GenieExecutor,
    _find_genie_cli,
)
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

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
    """Build a GenieExecutor with the genie binary resolution stubbed."""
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
            ex = GenieExecutor()
        assert ex._codex_path == "/opt/genie"

    def test_missing_binary_raises_with_genie_hint(self) -> None:
        with patch("omnigent.inner.genie_executor._find_genie_cli", return_value=None):
            with pytest.raises(ImportError, match="OMNIGENT_GENIE_PATH"):
                GenieExecutor()

    def test_find_genie_cli_uses_genie_name_and_env(self) -> None:
        with patch("omnigent.onboarding.genie_app_server.resolve_cli_binary") as resolve:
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
