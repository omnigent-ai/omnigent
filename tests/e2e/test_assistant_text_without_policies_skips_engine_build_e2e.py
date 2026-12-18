"""E2E: assistant text that no policy can see doesn't build a policy engine.

The server checks every assistant text segment against RESPONSE-phase policies
before it persists it: relayed harnesses at each text flush, other clients when
they post the message to ``/events``. Building the engine for that walks the
session's spawn tree and re-reads its labels, state and policies, so in a large
sub-agent family it costs tens of milliseconds of CPU per turn. When no policy can
fire, the engine has nothing to do, and ``POST /policies/evaluate`` already skips
the build in that case. The output check must too.

The server and runner are real, on SQLite, and the agent runs on the
openai-agents harness against a mock LLM. A bootstrap counts, in a file, the
server's ``build_policy_engine`` calls made for the output check. The session has
no policies; the test runs several turns and requires that none of them built an
engine for it. It then
attaches a session policy that denies every assistant response, and requires that
the next turn's text is replaced by the denial: the skip must not hide a policy
added while the session runs.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_assistant_text_without_policies_skips_engine_build_e2e.py -v -s
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.messages import all_message_text
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
    set_fallback_mock_llm,
)

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI imports the server, so every module that imports
# ``build_policy_engine`` gets the counting wrapper.
# Installed before the CLI imports the server, so every module that imports
# ``build_policy_engine`` gets the counting wrapper. Each build runs in a worker
# thread, and the wrapper records the function that thread was started for. The
# output check starts ``_build_policy_engine_from_spec`` itself; tool-call checks
# reach it through ``_build_policy_engine_for_context``, and the hook route through
# its own ``_build_engine``, so only the output check's builds are named for it.
_COUNT_ENGINE_BUILDS_BOOTSTRAP = """
import functools
import os
import traceback

from omnigent.runtime.policies import builder

_BUILDS_FILE = os.environ["E2E_ENGINE_BUILDS_FILE"]
_build = builder.build_policy_engine


_POOL_WORKER = os.path.join("concurrent", "futures", "thread.py")


def _thread_target():
    frames = traceback.extract_stack()
    for outer, inner in zip(frames, frames[1:]):
        if outer.name == "run" and outer.filename.endswith(_POOL_WORKER):
            return inner.name
    return "?"


@functools.wraps(_build)
def _counting_build_policy_engine(*args, **kwargs):
    with open(_BUILDS_FILE, "a") as builds:
        builds.write(_thread_target() + "\\n")
    return _build(*args, **kwargs)


builder.build_policy_engine = _counting_build_policy_engine

from omnigent.cli import main

main()
"""
_OUTPUT_CHECK_BUILD = "_build_policy_engine_from_spec"
_TURNS = 10
_DENY_REASON = "assistant output blocked by the e2e response policy"
_DENY_EVERY_RESPONSE = (
    'event.type == "response" '
    f'? {{"result": "DENY", "reason": "{_DENY_REASON}"}} '
    ': {"result": "ALLOW"}'
)
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _builds(path: Path) -> int:
    """How many policy engines the server's output check has built so far."""
    if not path.exists():
        return 0
    return sum(line == _OUTPUT_CHECK_BUILD for line in path.read_text().splitlines())


def _session_without_policies(client: httpx.Client, runner_id: str, mock_llm: str) -> str:
    """Create a runner-bound openai-agents session whose agent declares no policies."""
    model = f"mock-no-policy-{uuid.uuid4().hex[:6]}"
    spec = {
        "spec_version": 1,
        "name": model,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": model,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_llm}/v1"},
        },
        "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
        "skills_filter": "none",
    }
    # Every request for this agent's model, including any title generation, gets text.
    set_fallback_mock_llm(mock_llm, key=model, text="fallback reply")
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
        headers=_INTERNAL,
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    bind_session_runner(client.patch, "", session_id, runner_id)
    return session_id


def _turn(client: httpx.Client, session_id: str, mock_llm: str, token: str) -> str:
    """Run one turn whose prompt contains *token*; return the turn's assistant text."""
    configure_mock_llm(mock_llm, [{"text": f"reply {token}"}], match=token)
    response_id = send_user_message_to_session(
        client, session_id=session_id, content=f"Say something about {token}."
    )
    body = poll_session_until_terminal(
        client, session_id=session_id, response_id=response_id, timeout=120
    )
    assert body["status"] == "completed", body
    return all_message_text(body)


@pytest.mark.min_server_version("0.26.0")
@pytest.mark.timeout(600)
def test_assistant_text_without_policies_builds_no_engine_and_a_new_policy_still_denies(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_llm = isolated_mock_llm_server_url
    builds_file = tmp_path / "engine-builds"
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_COUNT_ENGINE_BUILDS_BOOTSTRAP,
            server_env={"E2E_ENGINE_BUILDS_FILE": str(builds_file)},
            server_cwd=_REPO,
            health_timeout=300,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        stack.start_runner(cwd=_REPO)
        session_id = _session_without_policies(client, stack.runner_id, mock_llm)

        before = _builds(builds_file)
        for i in range(_TURNS):
            token = f"plain-{i}-{uuid.uuid4().hex[:6]}"
            text = _turn(client, session_id, mock_llm, token)
            assert f"reply {token}" in text, text
        unpoliced_builds = _builds(builds_file) - before

        attached = client.post(
            f"/v1/sessions/{session_id}/policies",
            headers=_INTERNAL,
            json={
                "name": "deny-responses",
                "type": "python",
                "handler": "omnigent.policies.builtins.cel.cel_policy",
                "factory_params": {"expression": _DENY_EVERY_RESPONSE},
            },
        )
        attached.raise_for_status()
        before = _builds(builds_file)
        token = f"policed-{uuid.uuid4().hex[:6]}"
        policed_text = _turn(client, session_id, mock_llm, token)
        policed_builds = _builds(builds_file) - before

    print(
        json.dumps(
            {
                "turns_without_policies": _TURNS,
                "engine_builds_without_policies": unpoliced_builds,
                "engine_builds_for_policed_turn": policed_builds,
                "policed_turn_text": policed_text,
            }
        )
    )
    assert unpoliced_builds == 0, (
        f"{_TURNS} assistant turns with no policy built {unpoliced_builds} output-policy "
        "engines (expected 0)"
    )
    # The policy attached mid-run still decides the next turn's text.
    assert _DENY_REASON in policed_text, policed_text
    assert f"reply {token}" not in policed_text, policed_text
    assert policed_builds > 0, "the policed turn built no output-policy engine"
