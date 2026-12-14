"""Native Codex runs Omnigent's journal, timer and reminder tools without a default approval.

A real server and runner, the Codex CLI with its app-server, and the Omnigent MCP relay
run unchanged; only the Responses model is scripted. Each session calls every journal,
timer and reminder tool once in one Omnigent Codex mode, and must get each call's own
result with no approval card and without asking Codex's automatic reviewer. Controls: a
tool outside those families still raises a card, and an explicit per-tool
``approval_mode = "prompt"`` still raises one, whether it comes from the session's launch
arguments, the user's Codex config or the machine's managed config.

The runner sees test-owned ``/etc`` Claude and Codex config (see
``tests/_helpers/system_config.py``), so a machine's own Codex layers neither redirect
model traffic nor stand in for the managed-config scenario. Run with::

    .venv/bin/python -m pytest tests/e2e/test_codex_native_unprompted_tools_e2e.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest

from dev.repro_env.runtime import write_model_config
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY
from tests._helpers.compat import resolve_server_version
from tests._helpers.mock_llm import advertised_tool_names
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, send_user_text
from tests._helpers.system_config import (
    system_config_isolation_unavailable,
    system_config_runner_bootstrap,
)
from tests.e2e._native_tool_prompts import (
    FAMILY_CALLS,
    NOTE_BODY,
    SERVER_FEATURES,
    ToolRun,
    assert_family_ran,
    observe_calls,
    process_env,
    wait_for_tools,
)
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

# CI provides the namespaces and overlay, so a missing one fails there instead of skipping.
_ISOLATION_UNAVAILABLE = (
    None if os.environ.get("GITHUB_ACTIONS") == "true" else system_config_isolation_unavailable()
)

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(
        _ISOLATION_UNAVAILABLE is not None,
        reason=f"cannot give the runner test-owned /etc config: {_ISOLATION_UNAVAILABLE}",
    ),
    pytest.mark.skipif(
        sys.platform != "linux" or shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires Linux, the Codex CLI and tmux",
    ),
    pytest.mark.timeout(420),
]

_MODEL = "gpt-4o"
_NAMESPACE = "mcp__omnigent"
_REVIEWER = "codex-auto-review"
# Outside the families and not pre-approved, so Codex keeps its card for it.
_NEIGHBOUR_CALL = ("sys_session_create", {"agent": "unprompted-control"})
_ASKED = "sys_journal_write_note"
_ASK_TABLE = f'[mcp_servers.omnigent.tools.{_ASKED}]\napproval_mode = "prompt"\n'
_ASK_OVERRIDE = ["-c", f'mcp_servers.omnigent.tools.{_ASKED}.approval_mode="prompt"']
# Each Omnigent Codex mode as a session selects it; bypass is a label with no launch flags.
_MODES: dict[str, dict[str, Any]] = {
    mode: (
        {"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}}
        if mode == "bypass"
        else {"terminal_launch_args": launch_args}
    )
    for mode, launch_args in PERMISSION_LAUNCH_ARGS["codex-native"].items()
}


class _CodexStack:
    """A server and runner whose Codex reads the given user and managed config."""

    def __init__(
        self,
        resources: ExitStack,
        root: Path,
        mock_url: str,
        *,
        user_config: str | None,
        managed_config: str | None,
    ) -> None:
        self.mock_url = mock_url
        config = root / "omnigent-config"
        write_model_config(config, mock_url, "claude-sonnet-4-20250514", _MODEL)
        source_home = root / "codex-home"
        source_home.mkdir()
        if user_config is not None:
            (source_home / "config.toml").write_text(user_config)
        system_files = (
            {} if managed_config is None else {"codex/managed_config.toml": managed_config}
        )
        bootstrap = resources.enter_context(system_config_runner_bootstrap(system_files))
        native_state = resources.enter_context(
            tempfile.TemporaryDirectory(prefix="codex-unprompted-", dir="/tmp")
        )
        env = {
            "OMNIGENT_CONFIG_HOME": str(config),
            "OMNIGENT_CODEX_NATIVE_STATE_DIR": native_state,
            "CODEX_HOME": str(source_home),
            "TERM": "xterm-256color",
        }
        self.stack: ServerRunner = resources.enter_context(
            server_runner(
                root / "stack", base_env=process_env(), server_env={**env, **SERVER_FEATURES}
            )
        )
        self.stack.start_runner(bootstrap=bootstrap, env=env)
        self.client = resources.enter_context(
            httpx.Client(
                base_url=self.stack.base_url,
                timeout=60,
                trust_env=False,
                headers={"x-omnigent-background-session-titles": "off"},
            )
        )

    def run(
        self,
        mode: str,
        calls: tuple[tuple[str, dict[str, Any]], ...],
        *,
        extra_launch_args: tuple[str, ...] = (),
    ) -> ToolRun:
        """Run *calls* in one new session in *mode*; stop at a card or once all return."""
        marker = f"UNPROMPTED_{uuid.uuid4().hex[:10]}"
        metadata: dict[str, Any] = {"workspace": str(self.stack.workspace), **_MODES[mode]}
        if extra_launch_args:
            metadata["terminal_launch_args"] = [
                *metadata.get("terminal_launch_args", []),
                *extra_launch_args,
            ]
        session_id = str(
            create_native_session(
                self.client, self.stack.base_url, harness="codex", model=_MODEL, metadata=metadata
            )["session_id"]
        )
        try:
            bind_session_runner(
                self.client.patch,
                self.stack.base_url,
                session_id,
                self.stack.runner_id,
                timeout=180,
            )
            wait_for_tools(
                self.client,
                self.mock_url,
                session_id,
                f"PROBE_{marker}",
                lambda requests: _NAMESPACE in advertised_tool_names(requests),
            )
            call_ids = [f"call_{marker}_{index}" for index in range(len(calls))]
            run_token = f"{marker}_RUN_THE_TOOLS"
            # Longer than the probe's token, so this turn's resent history routes here.
            configure_mock_llm(
                self.mock_url,
                [
                    {
                        "tool_calls": [
                            {
                                "name": name,
                                "namespace": _NAMESPACE,
                                "arguments": json.dumps(args),
                                "call_id": call_id,
                            }
                        ]
                    }
                    for call_id, (name, args) in zip(call_ids, calls, strict=True)
                ]
                + [{"text": f"{marker}_DONE"}],
                match=run_token,
                required_tools=[_NAMESPACE],
            )
            send_user_text(self.client, session_id=session_id, text=f"Use the tools. {run_token}")
            run = observe_calls(self.client, self.mock_url, session_id, call_ids)
            reviewed = [
                request
                for request in get_mock_requests(self.mock_url, key=_REVIEWER)
                if marker in json.dumps(request)
            ]
            run.extra["auto_reviews"] = len(reviewed)
            return run
        finally:
            self.client.delete(f"/v1/sessions/{session_id}")


@pytest.fixture(scope="module")
def stacks(
    tmp_path_factory: pytest.TempPathFactory, mock_llm_server_url: str
) -> Iterator[Callable[[str], _CodexStack]]:
    """One stack per config profile, started on first use and shared by the module."""
    set_fallback_mock_llm(
        mock_llm_server_url, key="_policy_llm_", text='{"action":"allow","reason":""}'
    )
    # Codex's automatic reviewer allows everything it is asked about; only being asked counts.
    set_fallback_mock_llm(
        mock_llm_server_url,
        key=_REVIEWER,
        text=(
            '{"risk_level":"low","user_authorization":"high",'
            '"outcome":"allow","rationale":"Isolated test"}'
        ),
    )
    profiles: dict[str, tuple[str | None, str | None]] = {
        "plain": (None, None),
        "user-config": (_ASK_TABLE, None),
        "managed-config": (None, _ASK_TABLE),
    }
    started: dict[str, _CodexStack] = {}
    with ExitStack() as resources:

        def stack(profile: str) -> _CodexStack:
            if profile not in started:
                user, managed = profiles[profile]
                started[profile] = _CodexStack(
                    resources,
                    tmp_path_factory.mktemp(profile),
                    mock_llm_server_url,
                    user_config=user,
                    managed_config=managed,
                )
            return started[profile]

        yield stack


@pytest.fixture
def server_version(stacks: Callable[[str], _CodexStack]) -> str:
    """Check compatibility against the same server the scenarios use."""
    return resolve_server_version(stacks("plain").stack.base_url)


def _carded_for(run: ToolRun, tool: str) -> bool:
    return any(tool in card for card in run.cards)


# The approvals ship in the runner, and the reminder's exemption in the server.
@pytest.mark.min_server_version("0.26.0")
@pytest.mark.min_runner_version("0.26.0")
@pytest.mark.parametrize("mode", list(_MODES))
def test_family_tools_run_without_an_approval(
    stacks: Callable[[str], _CodexStack], mode: str
) -> None:
    run = stacks("plain").run(mode, FAMILY_CALLS)
    print(run.report())
    assert_family_ran(run, mode)
    assert run.extra["auto_reviews"] == 0, f"{mode}: Codex's reviewer was asked\n{run.report()}"


def test_a_tool_outside_the_families_still_raises_a_card(
    stacks: Callable[[str], _CodexStack],
) -> None:
    run = stacks("plain").run("ask-for-approval", (_NEIGHBOUR_CALL,))
    print(run.report())
    assert _carded_for(run, _NEIGHBOUR_CALL[0]), run.report()
    assert all(result is None for result in run.results.values()), run.report()


@pytest.mark.parametrize("source", ["launch-args", "user-config", "managed-config"])
def test_an_explicit_prompt_still_raises_a_card(
    stacks: Callable[[str], _CodexStack], source: str
) -> None:
    asked = next(call for call in FAMILY_CALLS if call[0] == _ASKED)
    profile = "plain" if source == "launch-args" else source
    extra = tuple(_ASK_OVERRIDE) if source == "launch-args" else ()
    run = stacks(profile).run("ask-for-approval", (asked,), extra_launch_args=extra)
    report = run.report()
    print(report)
    assert _carded_for(run, _ASKED), f"the explicit prompt raised no card\n{report}"
    assert all(result is None for result in run.results.values()), report
    assert NOTE_BODY not in run.journal, f"the asked note was written\n{report}"
