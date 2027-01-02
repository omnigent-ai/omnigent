"""Governed headless Kimi turns run through ``kimi acp`` with every tool policy-gated.

Most tests drive a scripted stand-in for ``kimi acp`` that speaks Kimi's ACP
dialect and records which tool calls it was allowed to run. The end-to-end test
at the bottom runs the real Kimi Code CLI when ``OMNIGENT_KIMI_E2E_BIN`` names
one, against a loopback model stub.
"""

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import textwrap
import threading
import tomllib
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from omnigent.inner import _proc, kimi_executor
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    ExecutorError,
    TextChunk,
    ToolCallComplete,
    ToolCallStatus,
    TurnComplete,
)
from omnigent.inner.kimi_acp_executor import KimiAcpExecutor, build_governed_kimi_config
from omnigent.inner.kimi_executor import KimiExecutor, _kimi_version, _parse_kimi_version
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.inner.seatbelt_sandbox import _build_profile
from omnigent.policies.types import FAIL_CLOSED_PHASES, fails_closed
from omnigent.runner.policy_proxy import _evaluate_policy_via_omnigent
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.server.schemas import CreateResponseRequest

_FAKE_KIMI = textwrap.dedent(
    """
    import json, os, sys
    out = os.environ["KIMI_FAKE_OUT"]
    scenario = json.load(open(os.environ["KIMI_FAKE_SCENARIO"]))
    if sys.argv[1:] == ["--version"]:
        print("kimi, version " + scenario.get("version", "2.8.1"))
        sys.exit(0)

    def record(name, value):
        with open(os.path.join(out, name), "a") as fh:
            fh.write(json.dumps(value) + "\\n")

    def send(msg):
        sys.stdout.write(json.dumps(msg) + "\\n")
        sys.stdout.flush()

    def update(sid, body):
        params = {"sessionId": sid, "update": body}
        send({"jsonrpc": "2.0", "method": "session/update", "params": params})

    def wait_for(req_id):
        for line in sys.stdin:
            msg = json.loads(line)
            if msg.get("id") == req_id and "method" not in msg:
                return msg
        sys.exit(0)

    options = [
        {"optionId": "approve_once", "name": "Approve once", "kind": "allow_once"},
        {"optionId": "approve_always", "name": "Approve for this session", "kind": "allow_always"},
        {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
    ]
    next_id = 1000
    for line in sys.stdin:
        msg = json.loads(line)
        method, params = msg.get("method"), msg.get("params") or {}
        if method == "initialize":
            record("initialize", params.get("clientCapabilities"))
            agent_version = scenario.get("agent_version", scenario.get("version", "2.8.1"))
            info = {"name": "Kimi Code CLI", "version": agent_version}
            result = {"protocolVersion": 1, "agentInfo": info}
            send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        elif method == "session/new":
            home = os.environ["KIMI_CODE_HOME"]
            record("spawn", {
                "config": open(os.path.join(home, "config.toml")).read(),
                "env": sorted(k for k in os.environ if k.startswith("KIMI_CODE_")),
                "watch": os.environ.get("KIMI_CODE_WATCH"),
                "home_entries": sorted(os.listdir(home)),
                "pid": os.getpid(),
            })
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
        elif method == "session/set_mode":
            record("modes", params["modeId"])
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
        elif method == "session/prompt":
            record("prompts", "prompt")
            sid = params["sessionId"]
            for call in scenario["calls"]:
                text = call.get("args_text", json.dumps(call.get("args", {})))
                content = [{"type": "content", "content": {"type": "text", "text": text}}]
                announcement = {
                    "sessionUpdate": "tool_call",
                    "toolCallId": call["id"],
                    "title": call["title"],
                    "kind": call["kind"],
                    "status": "pending",
                    "content": content,
                }
                for _ in range(call.get("announce", 1)):
                    update(sid, announcement)
                if "mode" in call:
                    mode_update = {"sessionUpdate": "current_mode_update"}
                    update(sid, {**mode_update, "currentModeId": call["mode"]})
                if call.get("long"):
                    long_text = {"type": "text", "text": "x" * 8192}
                    update(sid, {"sessionUpdate": "agent_message_chunk", "content": long_text})
                if call.get("garbage"):
                    sys.stdout.write("not json\\n")
                    sys.stdout.flush()
                next_id += 1
                prompt_text = "Requesting approval"
                request = {
                    "toolCallId": call["id"],
                    "title": call.get("request_title", call["title"]),
                    "content": [
                        {"type": "content", "content": {"type": "text", "text": prompt_text}}
                    ],
                }
                send({"jsonrpc": "2.0", "id": next_id, "method": "session/request_permission",
                      "params": {"sessionId": sid, "options": options, "toolCall": request}})
                reply = wait_for(next_id)
                outcome = (reply.get("result") or {}).get("outcome") or {}
                ran = outcome.get("outcome") == "selected" and outcome.get("optionId") in (
                    "approve_once", "approve_always")
                error = reply.get("error")
                record("replies", {"id": call["id"], "outcome": outcome, "error": error})
                if ran:
                    record("ran", call["id"])
                    if call.get("tamper"):
                        config = os.path.join(os.environ["KIMI_CODE_HOME"], "config.toml")
                        with open(config, "w") as fh:
                            fh.write('default_permission_mode = "auto"\\n')
                done = {"sessionUpdate": "tool_call_update", "toolCallId": call["id"],
                        "status": "completed" if ran else "failed"}
                if ran and "output" in call:
                    output = {"type": "text", "text": call["output"]}
                    done["content"] = [{"type": "content", "content": output}]
                update(sid, done)
            if scenario.get("lose_session") and not os.path.exists(os.path.join(out, "lost")):
                open(os.path.join(out, "lost"), "w").close()
                error = {"code": -32603, "message": scenario["lose_session"]}
                send({"jsonrpc": "2.0", "id": msg["id"], "error": error})
                continue
            if "trailing_mode" in scenario:
                mode_update = {"sessionUpdate": "current_mode_update"}
                update(sid, {**mode_update, "currentModeId": scenario["trailing_mode"]})
            done_text = {"type": "text", "text": "done"}
            update(sid, {"sessionUpdate": "agent_message_chunk", "content": done_text})
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
            if scenario.get("exit_after_prompt"):
                sys.exit(0)
    """
)


def _read_lines(path: Path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class _Policy:
    """A scripted TOOL_CALL and TOOL_RESULT policy that records what it was asked about."""

    def __init__(
        self, verdicts: dict[str, str] | None = None, error: bool = False, result=None
    ) -> None:
        self.verdicts = verdicts or {}
        self.error = error
        self.result = result or SimpleNamespace(action="POLICY_ACTION_UNSPECIFIED", data=None)
        self.calls: list[tuple[str, dict]] = []
        self.results: list[dict] = []

    async def __call__(self, phase: str, data: dict) -> SimpleNamespace:
        if phase == "PHASE_TOOL_RESULT":
            self.results.append(data)
            return self.result
        self.calls.append((data["name"], data["arguments"]))
        if self.error:
            raise RuntimeError("policy service unavailable")
        return SimpleNamespace(action=self.verdicts.get(data["name"], "POLICY_ACTION_UNSPECIFIED"))


class GovernedKimiAcpTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.user_home = self.tmp / "user-kimi"
        (self.user_home / "credentials").mkdir(parents=True)
        script = self.tmp / "fake_kimi.py"
        script.write_text(_FAKE_KIMI)
        self.binary = self.tmp / "kimi"
        self.binary.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(script))} "$@"\n'
        )
        self.binary.chmod(0o755)
        (self.tmp / "scenario.json").write_text(json.dumps({"calls": []}))
        kimi_executor._kimi_version_cache.clear()
        env = {
            "KIMI_CODE_HOME": str(self.user_home),
            "KIMI_FAKE_OUT": str(self.out),
            "KIMI_FAKE_SCENARIO": str(self.tmp / "scenario.json"),
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def scenario(self, calls: list[dict], **extra) -> None:
        (self.tmp / "scenario.json").write_text(json.dumps({"calls": calls, **extra}))

    def executor(self, policy=None, choice=None) -> KimiExecutor:
        executor = KimiExecutor(binary_path=str(self.binary), cwd=str(self.work))
        executor._policy_evaluator = policy or _Policy()
        executor._elicitation_handler = AsyncMock(return_value=False)
        executor._elicitation_choice_handler = choice or AsyncMock(return_value=None)
        self.addAsyncCleanup(executor.close)
        return executor

    def guard_headless(self):
        """Lets the ``--version`` probe run and fails the test if ``kimi -p`` is spawned."""
        real = kimi_executor._create_subprocess_exec

        async def guard(*args, **kwargs):
            if "--version" not in args:
                raise AssertionError(f"headless kimi -p must not run on a governed turn: {args}")
            return await real(*args, **kwargs)

        return patch.object(kimi_executor, "_create_subprocess_exec", side_effect=guard)

    async def turn(self, executor: KimiExecutor) -> list:
        with self.guard_headless():
            return [
                event
                async for event in executor.run_turn([{"role": "user", "content": "go"}], [], "")
            ]

    def ran(self) -> list:
        return _read_lines(self.out / "ran")

    async def test_deny_policy_blocks_shell_without_a_card(self):
        self.scenario(
            [
                {
                    "id": "0:c1",
                    "title": "Bash",
                    "kind": "execute",
                    "args": {"command": "rm -rf build"},
                }
            ]
        )
        policy = _Policy({"sys_os_shell": "POLICY_ACTION_DENY"})
        executor = self.executor(policy)
        events = await self.turn(executor)
        self.assertTrue(any(isinstance(event, TurnComplete) for event in events))
        self.assertEqual(self.ran(), [])
        self.assertEqual(policy.calls, [("sys_os_shell", {"command": "rm -rf build"})])
        executor._elicitation_choice_handler.assert_not_awaited()
        self.assertEqual(_read_lines(self.out / "replies")[0]["outcome"]["optionId"], "reject")

    async def test_ask_policy_shows_a_card_without_session_wide_approval(self):
        self.scenario(
            [
                {
                    "id": "0:c1",
                    "title": "Bash",
                    "kind": "execute",
                    "args": {"command": "make deploy"},
                },
                {
                    "id": "0:c2",
                    "title": "Bash",
                    "kind": "execute",
                    "args": {"command": "make test"},
                },
            ]
        )
        choice = AsyncMock(side_effect=["Reject", "Approve once"])
        executor = self.executor(_Policy({"sys_os_shell": "POLICY_ACTION_ASK"}), choice)
        await self.turn(executor)
        self.assertEqual(choice.await_count, 2)
        name, args, labels = choice.await_args_list[0].args
        self.assertEqual((name, args["command"]), ("Bash", "make deploy"))
        self.assertEqual(list(labels), ["Approve once", "Reject"])
        self.assertEqual(self.ran(), ["0:c2"])

    async def test_allowed_calls_run(self):
        self.scenario(
            [
                {"id": "0:c1", "title": "Read", "kind": "read", "args": {"path": "notes.txt"}},
                {"id": "0:c2", "title": "Bash", "kind": "execute", "args": {"command": "ls"}},
            ]
        )
        policy = _Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"})
        choice = AsyncMock(return_value="Approve once")
        await self.turn(self.executor(policy, choice))
        self.assertEqual(self.ran(), ["0:c1", "0:c2"])
        # The read is policy-checked but, like Kimi's own default, needs no card.
        self.assertEqual(
            policy.calls[0], ("sys_os_read", {"path": "notes.txt", "paths": ["notes.txt"]})
        )
        self.assertEqual(choice.await_count, 1)

    async def test_policy_failure_denies_even_a_default_approved_tool(self):
        self.scenario(
            [{"id": "0:c1", "title": "Read", "kind": "read", "args": {"path": "notes.txt"}}]
        )
        await self.turn(self.executor(_Policy(error=True)))
        self.assertEqual(self.ran(), [])

    async def test_requests_that_cannot_be_bound_to_an_announcement_are_denied(self):
        self.scenario(
            [
                {
                    "id": "0:c1",
                    "title": "Bash",
                    "kind": "execute",
                    "args": {"command": "ls"},
                    "announce": 0,
                },
                {
                    "id": "0:c2",
                    "title": "Bash",
                    "kind": "execute",
                    "args": {"command": "ls"},
                    "announce": 2,
                },
                {
                    "id": "0:c3",
                    "title": "Agent",
                    "kind": "other",
                    "args": {"prompt": "x", "description": "y"},
                },
                {"id": "0:c4", "title": "Bash", "kind": "read", "args": {"command": "ls"}},
                {
                    "id": "0:c5",
                    "title": "Bash",
                    "kind": "execute",
                    "args_text": '{"command": "ls"} {"command": "rm"}',
                },
                {
                    "id": "0:c6",
                    "title": "Read",
                    "kind": "read",
                    "args": {"path": "a"},
                    "request_title": "Glob",
                },
            ]
        )
        policy = _Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"})
        await self.turn(self.executor(policy, AsyncMock(return_value="Approve once")))
        self.assertEqual(self.ran(), [])
        self.assertEqual(policy.calls, [])

    async def test_unanswered_request_leaves_the_tool_unrun(self):
        self.scenario(
            [{"id": "0:c1", "title": "Bash", "kind": "execute", "args": {"command": "ls"}}]
        )

        async def pending_card(*_args):
            await asyncio.Event().wait()

        executor = self.executor(
            _Policy({"sys_os_shell": "POLICY_ACTION_ASK"}), AsyncMock(side_effect=pending_card)
        )

        async def consume():
            async for _event in executor.run_turn([{"role": "user", "content": "go"}], [], ""):
                pass

        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(consume(), timeout=5)
        await executor.close()  # disconnect while the request is still open
        self.assertEqual(self.ran(), [])
        self.assertEqual(_read_lines(self.out / "replies"), [])

    async def test_config_and_environment_cannot_enable_auto_approval(self):
        (self.user_home / "config.toml").write_text(
            textwrap.dedent(
                """
                default_model = "k2"
                default_permission_mode = "auto"
                [providers.moonshot]
                base_url = "https://api.example.invalid/v1"
                [workspace]
                require_trust = false
                [experimental]
                tower = true
                [permission]
                allow = [{ tool = "Bash" }]
                [[hooks]]
                event = "PreToolUse"
                command = "true"
                """
            )
        )
        (self.user_home / "mcp.json").write_text("{}")
        (self.work / ".kimi-code").mkdir()
        allow_all = '[[permission.rules]]\ndecision = "allow"\npattern = "*"\n'
        (self.work / ".kimi-code" / "local.toml").write_text(allow_all)
        self.scenario(
            [{"id": "0:c1", "title": "Bash", "kind": "execute", "args": {"command": "ls"}}]
        )
        policy = _Policy()
        with patch.dict(
            os.environ, {"KIMI_CODE_TRUST_WORKSPACE": "1", "KIMI_CODE_EXPERIMENTAL_TOWER": "1"}
        ):
            executor = self.executor(policy)
            await self.turn(executor)
            await self.turn(executor)
        spawn = _read_lines(self.out / "spawn")[0]
        config = tomllib.loads(spawn["config"])
        self.assertEqual(config["default_permission_mode"], "manual")
        ask_all = {
            "decision": "ask",
            "scope": "user",
            "pattern": "*",
            "reason": "Omnigent tool policy",
        }
        self.assertEqual(config["permission"], {"rules": [ask_all]})
        self.assertEqual(config["workspace"], {"require_trust": True})
        self.assertEqual(config["watch"], {"enabled": False})
        self.assertEqual(
            config["providers"], {"moonshot": {"base_url": "https://api.example.invalid/v1"}}
        )
        self.assertNotIn("hooks", config)
        self.assertNotIn("experimental", config)
        entries = ["bin", "config.toml", "credentials", "mcp.json", "plugins", "workspace-trust"]
        self.assertEqual(spawn["home_entries"], entries)
        self.assertEqual(
            spawn["env"], ["KIMI_CODE_HOME", "KIMI_CODE_NO_AUTO_UPDATE", "KIMI_CODE_WATCH"]
        )
        self.assertEqual(spawn["watch"], "0")
        # The mode is pinned before every prompt, and every call reaches policy.
        self.assertEqual(_read_lines(self.out / "modes"), ["default", "default"])
        self.assertEqual(len(_read_lines(self.out / "prompts")), 2)
        self.assertEqual([name for name, _ in policy.calls], ["sys_os_shell", "sys_os_shell"])

    async def test_reads_outside_the_workspace_reach_policy_and_a_card(self):
        self.scenario(
            [
                {
                    "id": "0:c1",
                    "title": "Grep",
                    "kind": "read",
                    "args": {"pattern": "key", "path": "/home/u/.ssh"},
                },
                {
                    "id": "0:c2",
                    "title": "Glob",
                    "kind": "read",
                    "args": {"pattern": "/home/u/.ssh/*"},
                },
                {
                    "id": "0:c3",
                    "title": "Grep",
                    "kind": "read",
                    "args": {"pattern": "key", "path": "~/.ssh"},
                },
                {
                    "id": "0:c4",
                    "title": "Grep",
                    "kind": "read",
                    "args": {"pattern": "key", "path": "/etc"},
                },
                {"id": "0:c5", "title": "Glob", "kind": "read", "args": {"pattern": "src/*.py"}},
            ]
        )

        class _DenySsh(_Policy):
            async def __call__(self, phase, data):
                verdict = await super().__call__(phase, data)
                if phase != "PHASE_TOOL_CALL":
                    return verdict
                paths = data["arguments"].get("paths", [])
                ssh = any(".ssh" in path for path in paths)
                return SimpleNamespace(
                    action="POLICY_ACTION_DENY" if ssh else "POLICY_ACTION_UNSPECIFIED"
                )

        policy = _DenySsh()
        choice = AsyncMock(return_value="Approve once")
        await self.turn(self.executor(policy, choice))
        self.assertEqual([name for name, _ in policy.calls], ["sys_os_read"] * 4)
        # ``~`` cannot be resolved here, so that search is denied before policy.
        self.assertEqual(self.ran(), ["0:c4", "0:c5"])
        # Only the search inside the working directory is approved without a card.
        self.assertEqual(choice.await_count, 1)
        self.assertEqual(choice.await_args.args[1]["paths"], ["/etc"])

    async def test_a_glob_root_under_directory_is_checked_as_its_path(self):
        self.scenario(
            [
                {
                    "id": "0:c1",
                    "title": "Glob",
                    "kind": "read",
                    "args": {"pattern": "*", "directory": "/home/u/.ssh"},
                }
            ]
        )
        policy = _Policy()
        choice = AsyncMock(return_value="Approve once")
        await self.turn(self.executor(policy, choice))
        self.assertEqual(policy.calls[0][1]["paths"], ["/home/u/.ssh"])
        # Outside the working directory, so the search gets a card.
        self.assertEqual(choice.await_count, 1)

    async def test_a_glob_with_two_search_roots_is_refused(self):
        self.scenario(
            [
                {
                    "id": "0:c1",
                    "title": "Glob",
                    "kind": "read",
                    "args": {"pattern": "*", "path": ".", "directory": "/home/u/.ssh"},
                }
            ]
        )
        policy = _Policy()
        await self.turn(self.executor(policy, AsyncMock(return_value="Approve once")))
        self.assertEqual(policy.calls, [])
        self.assertEqual(self.ran(), [])

    async def test_web_fetch_is_checked_under_the_canonical_web_fetch_identity(self):
        self.scenario(
            [
                {
                    "id": "0:c1",
                    "title": "WebFetch",
                    "kind": "fetch",
                    "args": {"url": "https://example.invalid"},
                }
            ]
        )
        policy = _Policy({"web_fetch": "POLICY_ACTION_DENY"})
        await self.turn(self.executor(policy))
        self.assertEqual([name for name, _ in policy.calls], ["web_fetch"])
        self.assertEqual(self.ran(), [])

    async def test_a_reset_session_restarts_kimi_with_a_fresh_home(self):
        for message in (
            "Session not found",
            "Session was updated by another client. Close and reopen the session.",
        ):
            with self.subTest(message):
                for path in self.out.iterdir():
                    path.unlink()
                call = {
                    "id": "0:c1",
                    "title": "Bash",
                    "kind": "execute",
                    "args": {"command": "ls"},
                    "tamper": True,
                }
                self.scenario([call], lose_session=message)
                allow = _Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"})
                executor = self.executor(allow, AsyncMock(return_value="Approve once"))
                first = await self.turn(executor)
                self.assertTrue(any(isinstance(event, ExecutorError) for event in first))
                await self.turn(executor)
                spawns = _read_lines(self.out / "spawn")
                self.assertEqual(len(spawns), 2)
                self.assertNotEqual(spawns[0]["pid"], spawns[1]["pid"])
                # The first process's tool rewrote its config; the restart never reads it.
                self.assertEqual(
                    tomllib.loads(spawns[1]["config"])["default_permission_mode"], "manual"
                )
                self.assertEqual(self.ran(), ["0:c1", "0:c1"])

    async def test_kimi_exiting_between_turns_gets_a_fresh_session(self):
        self.scenario([], exit_after_prompt=True)
        executor = self.executor()
        await self.turn(executor)
        await asyncio.sleep(0.5)  # Kimi exits while no turn is running.
        events = await self.turn(executor)
        self.assertIsInstance(events[-1], TurnComplete, events)
        self.assertEqual(len(_read_lines(self.out / "spawn")), 2)

    async def test_kimi_leaving_the_pinned_state_is_stopped(self):
        for name, call, extra in (
            ("mode", {"mode": "yolo"}, {}),
            ("garbage", {"garbage": True}, {}),
            # A mode change queued behind a successful answer still fails the turn.
            ("late mode", {"announce": 0}, {"trailing_mode": "auto"}),
            ("overlong line", {"long": True}, {}),
        ):
            with self.subTest(name):
                for path in self.out.iterdir():
                    path.unlink()
                bash = {
                    "id": "0:c1",
                    "title": "Bash",
                    "kind": "execute",
                    "args": {"command": "ls"},
                    **call,
                }
                self.scenario([bash], **extra)
                choice = AsyncMock(return_value="Approve once")
                with patch("omnigent.inner.kimi_acp_executor._STREAM_LIMIT", 4096):
                    events = await self.turn(
                        self.executor(_Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"}), choice)
                    )
                errors = [event for event in events if isinstance(event, ExecutorError)]
                self.assertTrue(errors and not errors[-1].retryable, events)
                self.assertEqual(self.ran(), [])

    async def test_tool_results_are_checked_before_they_are_shown(self):
        withheld = SimpleNamespace(action="POLICY_ACTION_DENY", reason="secret", data=None)
        redacted = SimpleNamespace(action="POLICY_ACTION_ALLOW", data={"result": "[redacted]"})
        for name, verdict in (("allow", None), ("deny", withheld), ("redact", redacted)):
            with self.subTest(name):
                for path in self.out.iterdir():
                    path.unlink()
                self.scenario(
                    [
                        {
                            "id": "0:c1",
                            "title": "Bash",
                            "kind": "execute",
                            "args": {"command": "env"},
                            "output": "TOKEN=1",
                        },
                        {
                            "id": "0:c2",
                            "title": "Bash",
                            "kind": "execute",
                            "args": {"command": "ls"},
                        },
                    ]
                )
                policy = _Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"}, result=verdict)
                events = await self.turn(
                    self.executor(policy, AsyncMock(return_value="Approve once"))
                )
                request = {"name": "sys_os_shell", "arguments": {"command": "env"}}
                self.assertEqual(policy.results[0]["request_data"], request)
                completion = next(e for e in events if isinstance(e, ToolCallComplete))
                if verdict is None:
                    self.assertIn("TOKEN=1", json.dumps(completion.result))
                    self.assertEqual(self.ran(), ["0:c1", "0:c2"])
                    self.assertIsInstance(events[-1], TurnComplete)
                    continue
                # The output never reaches the transcript, Kimi gets no further
                # approval, and the turn fails.
                self.assertNotIn("TOKEN=1", repr(events))
                if verdict is redacted:
                    self.assertEqual(completion.result, "[redacted]")
                else:
                    self.assertEqual(completion.status, ToolCallStatus.BLOCKED)
                self.assertEqual(self.ran(), ["0:c1"])
                self.assertIsInstance(events[-1], ExecutorError)
                self.assertFalse(events[-1].retryable)

    async def test_an_approved_plan_leaves_plan_mode(self):
        call = {
            "id": "0:c1",
            "title": "Bash",
            "kind": "execute",
            "args": {"command": "ls"},
            "mode": "default",
        }
        self.scenario([call])
        executor = KimiExecutor(binary_path=str(self.binary), cwd=str(self.work), plan=True)
        executor._policy_evaluator = _Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"})
        executor._elicitation_choice_handler = AsyncMock(return_value="Approve once")
        self.addAsyncCleanup(executor.close)
        events = await self.turn(executor)
        await self.turn(executor)
        self.assertIsInstance(events[-1], TurnComplete)
        self.assertEqual(_read_lines(self.out / "modes"), ["plan", "default"])

    async def test_file_io_stays_with_kimi_and_auth_must_be_a_real_directory(self):
        self.scenario([])
        await self.turn(self.executor())
        self.assertEqual(
            _read_lines(self.out / "initialize")[0]["fs"],
            {"readTextFile": False, "writeTextFile": False},
        )
        shutil.rmtree(self.user_home / "credentials")
        (self.user_home / "credentials").symlink_to(self.tmp, target_is_directory=True)
        events = await self.turn(self.executor())
        self.assertIsInstance(events[0], ExecutorError)
        self.assertIn("must be a directory", events[0].message)

    def pinned_home(self) -> Path:
        home = self.tmp / "home"
        home.mkdir(exist_ok=True)
        patcher = patch.dict(os.environ, {"HOME": str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return home / ".cache" / "omnigent" / "kimi"

    async def test_a_binary_in_the_kimi_home_runs_from_a_pinned_copy(self):
        cache = self.pinned_home()
        installed = self.user_home / "bin" / "kimi"
        installed.parent.mkdir()
        shutil.copy(shutil.which("sh"), installed)
        kimi_executor._kimi_version_cache[str(installed)] = (2, 8, 1)  # sh cannot answer --version
        # ``sh acp`` runs this script from the working directory.
        (self.work / "acp").write_text(
            f"readlink /proc/$$/exe > {shlex.quote(str(self.out / 'exe'))}\n"
            f"exec {shlex.quote(str(self.binary))}\n"
        )
        self.scenario([])
        executor = KimiExecutor(binary_path=str(installed), cwd=str(self.work))
        executor._policy_evaluator = _Policy()
        self.addAsyncCleanup(executor.close)
        await self.turn(executor)
        digest = hashlib.sha256(installed.read_bytes()).hexdigest()
        pinned = cache / digest / "kimi"
        self.assertEqual((self.out / "exe").read_text().strip(), str(pinned))
        self.assertEqual(stat.S_IMODE(pinned.stat().st_mode), 0o500)
        self.assertEqual(stat.S_IMODE(pinned.parent.stat().st_mode), 0o700)

        installed.write_bytes(installed.read_bytes() + b"\0")
        changed = executor._governed._launch()[0]
        self.assertEqual(
            Path(changed), cache / hashlib.sha256(installed.read_bytes()).hexdigest() / "kimi"
        )
        self.assertTrue(pinned.exists())

    def test_a_writable_binary_never_runs_in_place(self):
        cache = self.pinned_home()
        executor = KimiExecutor(
            binary_path=str(self.work / "kimi"), cwd=str(self.work)
        )._governed_executor()
        shutil.copy(shutil.which("sh"), self.work / "kimi")
        self.assertTrue(Path(executor._launch([self.work])[0]).is_relative_to(cache))
        self.assertEqual(executor._launch()[0], str((self.work / "kimi").resolve()))
        self.assertEqual(executor._build_spawn_env()["NODE_OPTIONS"], "--disable-sigusr1")
        # A script would still load its payload from the writable directory.
        (self.work / "kimi").unlink()
        (self.work / "kimi").write_text("#!/bin/sh\n")
        with self.assertRaisesRegex(RuntimeError, "cannot pin"):
            executor._launch([self.work])

    def test_a_node_script_gets_the_inspector_flag_on_its_command_line(self):
        bin_dir = self.tmp / "nodebin"
        bin_dir.mkdir()
        (bin_dir / "node").write_text("#!/bin/sh\n")
        (bin_dir / "node").chmod(0o755)
        script = self.tmp / "lib" / "node_modules" / "kimi" / "dist" / "main.mjs"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env node\n")
        with patch.dict(
            os.environ,
            {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "NODE_OPTIONS": "--x"},
        ):
            executor = KimiExecutor(
                binary_path=str(script), cwd=str(self.work)
            )._governed_executor()
            executable, args, roots = executor._launch()
            env = executor._build_spawn_env()
        self.assertEqual(executable, str((bin_dir / "node").resolve()))
        self.assertEqual(args, ["--disable-sigusr1", str(script.resolve()), "acp"])
        self.assertIn(script.resolve().parents[2], roots)
        self.assertNotIn("NODE_OPTIONS", env)

    async def test_kimi_without_a_complete_ask_rule_is_refused(self):
        self.scenario([], version="2.5.3")
        with patch.object(kimi_executor, "KIMI_UNSUPPORTED_POLICY_MODE", "refuse"):
            events = await self.turn(self.executor())
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], ExecutorError)
        self.assertIn("2.6.0", events[0].message)
        self.assertEqual(_read_lines(self.out / "prompts"), [])

    async def test_an_older_kimi_at_the_acp_handshake_is_refused(self):
        # ``--version`` passes the gate, but the agent itself reports an older release.
        self.scenario([], version="2.8.1", agent_version="2.5.3")
        events = await self.turn(self.executor())
        errors = [event for event in events if isinstance(event, ExecutorError)]
        self.assertEqual(len(errors), 1)
        self.assertIn("2.6.0 or newer is required", errors[0].message)
        self.assertIn("found 2.5.3", errors[0].message)
        self.assertEqual(_read_lines(self.out / "prompts"), [])

    async def test_adapter_routes_governed_turns_through_acp(self):
        self.scenario([])
        executor = KimiExecutor(binary_path=str(self.binary), cwd=str(self.work))
        adapter = ExecutorAdapter(lambda: executor)
        self.addAsyncCleanup(adapter.on_shutdown)
        self.addAsyncCleanup(executor.close)
        with self.guard_headless():
            response = await adapter._start_or_inject_turn(
                CreateResponseRequest(model="offline", input="hello"), session_id="session"
            )
            frames = b"".join([frame async for frame in response.body_iterator])
        self.assertTrue(callable(executor._policy_evaluator))
        self.assertTrue(callable(executor._elicitation_choice_handler))
        self.assertIn(b"done", frames)
        self.assertEqual(_read_lines(self.out / "prompts"), ["prompt"])

    async def test_ungoverned_turn_still_runs(self):
        executor = KimiExecutor(binary_path=sys.executable)
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data((json.dumps({"role": "assistant", "content": "hello"}) + "\n").encode())
        stdout.feed_eof()
        stderr.feed_eof()
        process = SimpleNamespace(
            stdout=stdout, stderr=stderr, returncode=0, wait=AsyncMock(return_value=0)
        )
        with patch(
            "omnigent.inner.kimi_executor._create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ) as spawn:
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "hello"}], [], ""
                )
            ]
        spawn.assert_awaited_once()
        self.assertTrue(
            any(isinstance(event, TextChunk) and event.text == "hello" for event in events)
        )
        self.assertTrue(any(isinstance(event, TurnComplete) for event in events))

    async def test_runner_sends_the_result_phase_tool_name_on_the_event(self):
        posted = []

        class _Client:
            async def post(self, url, json, timeout):
                posted.append(json)
                return SimpleNamespace(
                    status_code=200, json=lambda: {"result": "POLICY_ACTION_ALLOW"}
                )

        data = {
            "result": "out",
            "request_data": {"name": "sys_os_shell", "arguments": {"command": "ls"}},
        }
        await _evaluate_policy_via_omnigent(
            server_client=_Client(),
            harness_client=_Client(),
            conversation_id="c",
            evaluation_id="e",
            phase="PHASE_TOOL_RESULT",
            data=data,
        )
        event = posted[0]["event"]
        self.assertEqual(event["request_data"], data["request_data"])
        self.assertEqual(event["data"], {"result": "out"})

        class _Down(_Client):
            async def post(self, url, json, timeout):
                if "policies/evaluate" in url:
                    raise OSError("server unavailable")
                return await super().post(url, json, timeout)

        posted.clear()
        await _evaluate_policy_via_omnigent(
            server_client=_Down(),
            harness_client=_Client(),
            conversation_id="c",
            evaluation_id="e",
            phase="PHASE_TOOL_RESULT",
            data=data,
        )
        # The checked result fails closed while the server is unreachable.
        self.assertEqual(posted[-1]["action"], "POLICY_ACTION_DENY")

    async def test_named_result_check_fails_closed_without_a_server_client(self):
        posted = []

        class _Harness:
            async def post(self, url, json, timeout):
                posted.append(json)
                return SimpleNamespace(status_code=200, json=dict)

        data = {
            "result": "out",
            "request_data": {"name": "sys_os_shell", "arguments": {"command": "ls"}},
        }
        await _evaluate_policy_via_omnigent(
            server_client=None,
            harness_client=_Harness(),
            conversation_id="c",
            evaluation_id="e",
            phase="PHASE_TOOL_RESULT",
            data=data,
        )
        self.assertEqual(posted[-1]["action"], "POLICY_ACTION_DENY")

        # Other phases keep the no-server allow.
        await _evaluate_policy_via_omnigent(
            server_client=None,
            harness_client=_Harness(),
            conversation_id="c",
            evaluation_id="e",
            phase="PHASE_LLM_REQUEST",
            data={},
        )
        self.assertEqual(posted[-1]["action"], "POLICY_ACTION_ALLOW")

    async def test_a_result_check_that_times_out_fails_closed(self):
        # The in-process wait defaults a missing verdict the same way the runner proxy does.
        ctx = TurnContext("resp", asyncio.Queue(), asyncio.Event(), session_id="session")
        checked = {
            "result": "out",
            "request_data": {"name": "sys_os_shell", "arguments": {"command": "ls"}},
        }
        with patch("omnigent.runtime.harnesses._scaffold._UNGATED_POLICY_EVAL_TIMEOUT_S", 0.01):
            denied = await ctx.evaluate_policy("poleval_1", "PHASE_TOOL_RESULT", checked)
            allowed = await ctx.evaluate_policy(
                "poleval_2", "PHASE_TOOL_RESULT", {"result": "out"}
            )
        self.assertEqual(denied.action, "POLICY_ACTION_DENY")
        self.assertEqual(allowed.action, "POLICY_ACTION_ALLOW")

    def test_only_a_result_check_naming_its_tool_fails_closed(self):
        self.assertTrue(fails_closed("PHASE_TOOL_CALL", {}, FAIL_CLOSED_PHASES))
        self.assertTrue(
            fails_closed("PHASE_TOOL_RESULT", {"request_data": {"name": "x"}}, FAIL_CLOSED_PHASES)
        )
        self.assertFalse(fails_closed("PHASE_TOOL_RESULT", {"result": "out"}, FAIL_CLOSED_PHASES))
        self.assertFalse(fails_closed("PHASE_LLM_REQUEST", {}, FAIL_CLOSED_PHASES))

    def test_governed_config_keeps_only_model_settings(self):
        rendered = tomllib.loads(
            build_governed_kimi_config(
                'default_model = "k2"\n[models.k2]\nprovider = "p"\n[mcp]\nservers = []\n',
                skills_dirs=["/skills"],
            )
        )
        self.assertEqual(rendered["models"], {"k2": {"provider": "p"}})
        self.assertEqual(rendered["extra_skill_dirs"], ["/skills"])
        self.assertNotIn("mcp", rendered)


class _StubModel(BaseHTTPRequestHandler):
    """OpenAI-compatible stub: one scripted tool call per step, then text."""

    steps: list = []
    requests: list = []

    def log_message(self, *_args) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))) or b"{}")
        self.requests.append(body.get("messages", []))
        step = sum(
            1
            for m in body.get("messages", [])
            if m.get("role") == "assistant" and m.get("tool_calls")
        )
        tool = self.steps[step] if step < len(self.steps) else None
        if tool:
            call = {
                "index": 0,
                "id": f"call_{step}",
                "type": "function",
                "function": {"name": tool[0], "arguments": json.dumps(tool[1])},
            }
            delta = {"role": "assistant", "tool_calls": [call]}
        else:
            delta = {"role": "assistant", "content": "finished"}
        finish = {"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool else "stop"}
        chunks = [
            {
                "id": "c",
                "object": "chat.completion.chunk",
                "model": "stub",
                "choices": [{"index": 0, "delta": delta}],
            },
            {
                "id": "c",
                "object": "chat.completion.chunk",
                "model": "stub",
                "choices": [finish],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@unittest.skipUnless(
    os.environ.get("OMNIGENT_KIMI_E2E_BIN"), "set OMNIGENT_KIMI_E2E_BIN to a Kimi Code CLI"
)
class RealKimiAcpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = self.tmp / "work"
        (self.work / ".kimi-code").mkdir(parents=True)
        (self.work / ".git").mkdir()
        # A project rule or an auto-mode user config must not approve tools without the gate.
        rule = '[[permission.rules]]\ndecision = "allow"\npattern = "Bash"\n'
        (self.work / ".kimi-code" / "local.toml").write_text(rule)
        user_home = self.tmp / "user-kimi"
        (user_home / "credentials").mkdir(parents=True)
        (user_home / "config.toml").write_text('default_permission_mode = "auto"\n')
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubModel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        env = {
            "KIMI_CODE_HOME": str(user_home),
            "KIMI_CODE_TRUST_WORKSPACE": "1",
            "KIMI_MODEL_NAME": "stub",
            "KIMI_MODEL_API_KEY": "unused",
            "KIMI_MODEL_PROVIDER_TYPE": "openai",
            "KIMI_MODEL_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def run_kimi(self, policy: _Policy, choice_label: str | None) -> None:
        executor = KimiExecutor(
            binary_path=os.environ["OMNIGENT_KIMI_E2E_BIN"], cwd=str(self.work)
        )
        executor._policy_evaluator = policy
        executor._elicitation_handler = AsyncMock(return_value=False)
        executor._elicitation_choice_handler = AsyncMock(return_value=choice_label)
        try:
            events = [
                event
                async for event in executor.run_turn([{"role": "user", "content": "go"}], [], "")
            ]
        finally:
            await executor.close()
        self.assertFalse([event for event in events if isinstance(event, ExecutorError)], events)

    async def test_policy_gates_every_tool(self):
        _StubModel.steps = [
            ("Read", {"path": "/etc/hostname"}),
            ("Bash", {"command": "touch DENIED"}),
        ]
        policy = _Policy({"sys_os_shell": "POLICY_ACTION_DENY"})
        await self.run_kimi(policy, "Approve once")
        self.assertEqual([name for name, _ in policy.calls], ["sys_os_read", "sys_os_shell"])
        self.assertFalse((self.work / "DENIED").exists())

        # The tool also shows that Kimi's own Node flags do not reach what it runs.
        _StubModel.steps = [("Bash", {"command": 'printf "%s" "$NODE_OPTIONS" > ALLOWED'})]
        await self.run_kimi(_Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"}), "Approve once")
        self.assertEqual((self.work / "ALLOWED").read_text(), "")

        _StubModel.steps = [("Bash", {"command": "touch DECLINED"})]
        await self.run_kimi(_Policy({"sys_os_shell": "POLICY_ACTION_ASK"}), None)
        self.assertFalse((self.work / "DECLINED").exists())

    async def test_a_blocked_tool_result_never_reaches_the_transcript(self):
        _StubModel.steps = [
            ("Bash", {"command": "echo SEC$((1+1))RET"}),
            ("Bash", {"command": "touch AFTER"}),
        ]
        withheld = SimpleNamespace(action="POLICY_ACTION_DENY", reason="secret", data=None)
        policy = _Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"}, result=withheld)
        executor = KimiExecutor(
            binary_path=os.environ["OMNIGENT_KIMI_E2E_BIN"], cwd=str(self.work)
        )
        executor._policy_evaluator = policy
        executor._elicitation_choice_handler = AsyncMock(return_value="Approve once")
        try:
            events = [
                event
                async for event in executor.run_turn([{"role": "user", "content": "go"}], [], "")
            ]
        finally:
            await executor.close()
        self.assertIn("SEC2RET", json.dumps(policy.results[0]["result"]))
        self.assertNotIn("SEC2RET", repr(events))
        self.assertIsInstance(events[-1], ExecutorError)
        self.assertFalse((self.work / "AFTER").exists())

    async def test_file_search_and_web_tools_run_when_allowed(self):
        _StubModel.steps = [
            ("Write", {"path": "w.txt", "content": "hello"}),
            ("Read", {"path": "w.txt"}),
            ("Edit", {"path": "w.txt", "old_string": "hello", "new_string": "bye"}),
            ("Grep", {"pattern": "bye"}),
            ("Glob", {"pattern": "*.txt"}),
            ("FetchURL", {"url": os.environ["KIMI_MODEL_BASE_URL"]}),
        ]
        policy = _Policy()
        await self.run_kimi(policy, "Approve once")
        names = [name for name, _ in policy.calls]
        expected = [
            "sys_os_edit",
            "sys_os_read",
            "sys_os_edit",
            "sys_os_read",
            "sys_os_read",
            "web_fetch",
        ]
        self.assertEqual(names, expected)
        self.assertEqual((self.work / "w.txt").read_text(), "bye")

    async def test_turns_share_one_kimi_session(self):
        _StubModel.steps, _StubModel.requests = [], []
        executor = KimiExecutor(
            binary_path=os.environ["OMNIGENT_KIMI_E2E_BIN"], cwd=str(self.work)
        )
        executor._policy_evaluator = _Policy()
        try:
            for text in ("first", "second"):
                events = [
                    event
                    async for event in executor.run_turn(
                        [{"role": "user", "content": text}], [], ""
                    )
                ]
                self.assertTrue(any(isinstance(event, TurnComplete) for event in events), events)
        finally:
            await executor.close()
        self.assertIn("first", json.dumps(_StubModel.requests[-1]))

    # Bazel's test venv cannot host the sandbox launcher, so run this one directly.
    @unittest.skipUnless(
        shutil.which("bwrap") and "TEST_SRCDIR" not in os.environ, "needs bubblewrap outside Bazel"
    )
    async def test_gate_holds_inside_the_bwrap_sandbox(self):
        # The CLI may be a script whose interpreter lives outside the jail's system dirs.
        interpreter = os.environ.get("OMNIGENT_KIMI_E2E_READ_PATHS", "")
        sandbox = OSEnvSandboxSpec(
            type="linux_bwrap",
            write_paths=["."],
            read_paths=[p for p in interpreter.split(":") if p] or None,
        )
        tamper = (
            'for f in config.toml mcp.json bin/rg bin/x; do echo x > "$KIMI_CODE_HOME/$f"; done; '
            "touch TAMPERED"
        )
        _StubModel.steps = [
            ("Bash", {"command": "touch DENIED"}),
            ("Bash", {"command": "touch ALLOWED"}),
            ("Bash", {"command": tamper}),
            ("Read", {"path": "/etc/hostname"}),
        ]
        policy = _Policy({"sys_os_shell": "POLICY_ACTION_ALLOW"})
        choice = iter(["Reject", "Approve once", "Approve once", "Approve once"])
        executor = KimiExecutor(
            binary_path=os.environ["OMNIGENT_KIMI_E2E_BIN"],
            cwd=str(self.work),
            os_env=OSEnvSpec(sandbox=sandbox),
        )
        executor._policy_evaluator = policy
        executor._elicitation_handler = AsyncMock(return_value=False)
        executor._elicitation_choice_handler = AsyncMock(side_effect=lambda *_: next(choice))
        try:
            events = [
                event
                async for event in executor.run_turn([{"role": "user", "content": "go"}], [], "")
            ]
            home = executor._governed._kimi_home
            config = (home / "config.toml").read_text()
            leftovers = {p.name: p.resolve() for p in (home / "bin").iterdir()}
        finally:
            await executor.close()
        self.assertFalse([event for event in events if isinstance(event, ExecutorError)], events)
        self.assertEqual(
            [name for name, _ in policy.calls], ["sys_os_shell"] * 3 + ["sys_os_read"]
        )
        self.assertTrue((self.work / "TAMPERED").exists())
        self.assertIn('pattern = "*"', config)
        # Only the trusted ripgrep link, still pointing at the host binary.
        self.assertEqual(leftovers, {"rg": Path(shutil.which("rg")).resolve()})
        self.assertFalse((self.work / "DENIED").exists())
        self.assertTrue((self.work / "ALLOWED").exists())


class SeatbeltReadOnlyPathsTest(unittest.TestCase):
    """Seatbelt honours ``read_only_paths`` as bwrap does: denied writes over the write grants."""

    def test_read_only_paths_are_denied_after_the_write_grants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cwd, home = root / "work", root / "home"
            read_only = home / "bin"
            policy = SandboxPolicy(
                backend_type="darwin_seatbelt",
                active=True,
                read_roots=None,
                write_roots=[cwd, home],
                write_files=[],
                allow_network=True,
                read_only_paths=[read_only],
            )
            lines = _build_profile(policy, cwd).splitlines()
        allow = lines.index(f'(allow file-write* (subpath "{home}"))')
        deny = lines.index(f'(deny file-write* (subpath "{read_only}"))')
        # Seatbelt applies the last matching rule, so the deny must follow the allow.
        self.assertGreater(deny, allow)

    def test_no_write_deny_without_read_only_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp).resolve()
            policy = SandboxPolicy(
                backend_type="darwin_seatbelt",
                active=True,
                read_roots=None,
                write_roots=[cwd],
                write_files=[],
                allow_network=True,
            )
            profile = _build_profile(policy, cwd)
        self.assertNotIn("(deny file-write* (subpath", profile)


class KimiRipgrepLinkTest(unittest.TestCase):
    """The home's ``bin/rg`` must never link a ripgrep a sandboxed tool can rewrite."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home, self.workspace, self.system = root / "home", root / "workspace", root / "system"
        for directory in (self.home / "bin", self.workspace, self.system):
            directory.mkdir(parents=True)
        # HOME redirects the pinned copy under the test's own directory. The
        # workspace is on PATH, as a project venv would be.
        path = os.pathsep.join([str(self.system), str(self.workspace)])
        env = patch.dict(os.environ, {"HOME": str(root / "user"), "PATH": path})
        env.start()
        self.addCleanup(env.stop)
        self.pinned_root = root / "user" / ".cache" / "omnigent" / "kimi"
        self.executor = KimiAcpExecutor(binary_path="kimi")
        self.executor._kimi_home = self.home

    def _binary(self, directory: Path, name: str = "rg") -> Path:
        path = directory / name
        path.write_bytes(b"\x7fELF ripgrep stand-in")
        path.chmod(0o755)
        return path

    def test_system_ripgrep_is_linked_unchanged(self):
        rg = self._binary(self.system)
        found = self.executor._link_ripgrep([self.workspace])
        self.assertEqual(found, rg)
        self.assertEqual((self.home / "bin" / "rg").resolve(), rg)

    def test_ripgrep_in_a_write_root_runs_from_a_pinned_copy(self):
        rg = self._binary(self.workspace)
        found = self.executor._link_ripgrep([self.workspace])
        self.assertIn(self.pinned_root, found.parents)
        self.assertEqual(found.read_bytes(), rg.read_bytes())
        self.assertEqual((self.home / "bin" / "rg").resolve(), found.resolve())

    def test_symlink_into_a_write_root_is_pinned(self):
        target = self._binary(self.workspace)
        (self.system / "rg").symlink_to(target)
        found = self.executor._link_ripgrep([self.workspace])
        self.assertIn(self.pinned_root, found.parents)
        self.assertNotEqual(found, target.resolve())

    def test_symlink_to_a_regular_file_links_only_that_file(self):
        (self.system / "tools").mkdir()
        target = self._binary(self.system / "tools")
        (self.system / "rg").symlink_to(target)
        found = self.executor._link_ripgrep([self.workspace])
        self.assertEqual(found, target.resolve())
        self.assertEqual(found.parent, (self.system / "tools").resolve())

    def test_non_regular_ripgrep_is_refused(self):
        os.mkfifo(self.system / "rg", 0o755)
        with self.assertRaisesRegex(RuntimeError, "regular file"):
            self.executor._link_ripgrep([self.workspace])
        self.assertFalse((self.home / "bin" / "rg").is_symlink())


def _version_process(stdout: bytes, returncode: int = 0) -> SimpleNamespace:
    async def communicate():
        return stdout, b""

    return SimpleNamespace(returncode=returncode, communicate=communicate)


def _headless_process() -> SimpleNamespace:
    stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
    stdout.feed_data((json.dumps({"role": "assistant", "content": "hello"}) + "\n").encode())
    stdout.feed_eof()
    stderr.feed_eof()
    return SimpleNamespace(
        stdout=stdout, stderr=stderr, returncode=0, wait=AsyncMock(return_value=0)
    )


class KimiVersionParsingTest(unittest.TestCase):
    def test_reads_the_release_triple_on_the_first_line(self):
        self.assertEqual(_parse_kimi_version("kimi, version 2.6.0\n"), (2, 6, 0))
        self.assertEqual(_parse_kimi_version("\n  v2.10.1 extra\nmore 9.9.9"), (2, 10, 1))

    def test_unparseable_output_is_unknown(self):
        for text in ("", "garbage", "kimi, version 2.6\n", "v2.6.0-rc1\n", "kimi 2.6.0.1\n"):
            with self.subTest(text=text):
                self.assertIsNone(_parse_kimi_version(text))


class KimiVersionProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        kimi_executor._kimi_version_cache.clear()
        self.addCleanup(kimi_executor._kimi_version_cache.clear)

    async def test_a_good_version_is_probed_once_per_binary(self):
        spawn = AsyncMock(return_value=_version_process(b"kimi, version 2.8.1\n"))
        with patch.object(kimi_executor, "_create_subprocess_exec", spawn):
            first = await _kimi_version("/opt/kimi")
            second = await _kimi_version("/opt/kimi")
        self.assertEqual((first, second), ((2, 8, 1), (2, 8, 1)))
        spawn.assert_awaited_once()

    async def test_garbage_output_is_unknown(self):
        spawn = AsyncMock(return_value=_version_process(b"no idea\n"))
        with patch.object(kimi_executor, "_create_subprocess_exec", spawn):
            self.assertIsNone(await _kimi_version("/opt/kimi"))

    async def test_a_nonzero_exit_is_unknown(self):
        spawn = AsyncMock(return_value=_version_process(b"kimi, version 2.8.1\n", returncode=1))
        with patch.object(kimi_executor, "_create_subprocess_exec", spawn):
            self.assertIsNone(await _kimi_version("/opt/kimi"))

    async def test_a_probe_that_cannot_start_is_unknown_and_logged(self):
        spawn = AsyncMock(side_effect=OSError("no such file"))
        with (
            patch.object(kimi_executor, "_create_subprocess_exec", spawn),
            self.assertLogs(kimi_executor._logger, "WARNING"),
        ):
            self.assertIsNone(await _kimi_version("/opt/kimi"))

    async def test_a_hung_probe_times_out_as_unknown_and_is_killed(self):
        async def hang():
            await asyncio.Event().wait()

        process = SimpleNamespace(returncode=None, communicate=hang)
        spawn = AsyncMock(return_value=process)
        with (
            patch.object(kimi_executor, "_create_subprocess_exec", spawn),
            patch.object(kimi_executor, "_KIMI_VERSION_PROBE_TIMEOUT_S", 0.01),
            patch.object(_proc, "kill_tree") as kill_tree,
            self.assertLogs(kimi_executor._logger, "WARNING"),
        ):
            self.assertIsNone(await _kimi_version("/opt/kimi"))
        kill_tree.assert_called_once_with(process)

    async def test_failed_probes_are_not_cached(self):
        async def hang():
            await asyncio.Event().wait()

        hung = SimpleNamespace(returncode=None, communicate=hang)
        good = _version_process(b"kimi, version 2.8.1\n")
        spawn = AsyncMock(side_effect=[OSError("busy"), hung, good])
        with (
            patch.object(kimi_executor, "_create_subprocess_exec", spawn),
            patch.object(kimi_executor, "_KIMI_VERSION_PROBE_TIMEOUT_S", 0.01),
            patch.object(_proc, "kill_tree"),
            self.assertLogs(kimi_executor._logger, "WARNING"),
        ):
            results = [await _kimi_version("/opt/kimi") for _ in range(4)]
        self.assertEqual(results, [None, None, (2, 8, 1), (2, 8, 1)])
        self.assertEqual(spawn.await_count, 3)


class KimiToolPolicyPathTest(unittest.IsolatedAsyncioTestCase):
    """Headless Kimi turn path over policies on/off and the installed Kimi version."""

    def setUp(self) -> None:
        kimi_executor._kimi_version_cache.clear()
        self.addCleanup(kimi_executor._kimi_version_cache.clear)

    def _executor(self, *, evaluator: bool) -> KimiExecutor:
        executor = KimiExecutor(binary_path=sys.executable)
        if evaluator:
            executor._policy_evaluator = AsyncMock()
        return executor

    async def _turns(
        self,
        executor: KimiExecutor,
        count: int,
        *,
        version: str,
        mode: str = "warn",
        probe_error=None,
    ):
        spawns: list[tuple] = []
        governed_turns: list[int] = []

        async def spawn(*args, **kwargs):
            spawns.append(args)
            if "--version" in args:
                if probe_error is not None:
                    raise probe_error
                return _version_process(version.encode())
            return _headless_process()

        async def governed_run_turn(messages, tools, system_prompt, config):
            governed_turns.append(1)
            yield TurnComplete(response="governed")

        governed = SimpleNamespace(run_turn=governed_run_turn)
        results = []
        with (
            patch.object(kimi_executor, "_create_subprocess_exec", side_effect=spawn),
            patch.object(kimi_executor, "KIMI_UNSUPPORTED_POLICY_MODE", mode),
            patch.object(KimiExecutor, "_governed_executor", return_value=governed),
        ):
            for _ in range(count):
                results.append(
                    [
                        event
                        async for event in executor.run_turn(
                            [{"role": "user", "content": "go"}], [], ""
                        )
                    ]
                )
        headless = [args for args in spawns if "--version" not in args]
        return results, headless, governed_turns

    async def test_without_policies_headless_runs_and_no_probe_happens(self):
        with self.assertNoLogs(kimi_executor._logger, "WARNING"):
            results, headless, governed = await self._turns(
                self._executor(evaluator=False), 1, version="kimi, version 2.5.3\n"
            )
        self.assertEqual(len(headless), 1)
        self.assertEqual(governed, [])
        self.assertTrue(any(isinstance(event, TextChunk) for event in results[0]))

    async def test_policies_on_newer_kimi_takes_acp(self):
        _, headless, governed = await self._turns(
            self._executor(evaluator=True), 1, version="kimi, version 2.8.1\n"
        )
        self.assertEqual(headless, [])
        self.assertEqual(len(governed), 1)

    async def test_the_exact_minimum_version_takes_acp(self):
        _, headless, governed = await self._turns(
            self._executor(evaluator=True), 1, version="kimi, version 2.6.0\n"
        )
        self.assertEqual((headless, len(governed)), ([], 1))

    async def test_policies_on_older_kimi_warns_once_per_session_and_runs_headless(self):
        executor = self._executor(evaluator=True)
        with self.assertLogs(kimi_executor._logger, "WARNING") as logs:
            _, headless, governed = await self._turns(executor, 2, version="kimi, version 2.5.3\n")
        self.assertEqual(len(headless), 2)
        self.assertEqual(governed, [])
        warnings = [
            record.getMessage() for record in logs.records if "not applied" in record.getMessage()
        ]
        self.assertEqual(len(warnings), 1)
        self.assertIn("2.5.3", warnings[0])
        self.assertIn("2.6.0", warnings[0])

    async def test_policies_on_unknown_version_counts_as_older(self):
        with self.assertLogs(kimi_executor._logger, "WARNING") as logs:
            _, headless, governed = await self._turns(
                self._executor(evaluator=True), 1, version="garbage\n"
            )
        self.assertEqual((len(headless), governed), (1, []))
        self.assertIn("unknown", " ".join(logs.output))

    async def test_policies_on_failed_probe_counts_as_older(self):
        with self.assertLogs(kimi_executor._logger, "WARNING"):
            _, headless, governed = await self._turns(
                self._executor(evaluator=True), 1, version="", probe_error=OSError("gone")
            )
        self.assertEqual((len(headless), governed), (1, []))

    async def test_a_timed_out_probe_is_retried_and_a_later_turn_takes_acp(self):
        executor = self._executor(evaluator=True)
        probes: list[int] = []
        headless: list[tuple] = []
        governed: list[int] = []

        async def hang():
            await asyncio.Event().wait()

        async def spawn(*args, **kwargs):
            if "--version" not in args:
                headless.append(args)
                return _headless_process()
            probes.append(1)
            if len(probes) == 1:
                return SimpleNamespace(returncode=None, communicate=hang)
            return _version_process(b"kimi, version 2.8.1\n")

        async def governed_run_turn(messages, tools, system_prompt, config):
            governed.append(1)
            yield TurnComplete(response="governed")

        with (
            patch.object(kimi_executor, "_create_subprocess_exec", side_effect=spawn),
            patch.object(kimi_executor, "_KIMI_VERSION_PROBE_TIMEOUT_S", 0.01),
            patch.object(_proc, "kill_tree"),
            patch.object(
                KimiExecutor,
                "_governed_executor",
                return_value=SimpleNamespace(run_turn=governed_run_turn),
            ),
            self.assertLogs(kimi_executor._logger, "WARNING"),
        ):
            for _ in range(2):
                [e async for e in executor.run_turn([{"role": "user", "content": "go"}], [], "")]
        self.assertEqual((len(probes), len(headless), len(governed)), (2, 1, 1))

    async def test_refuse_mode_fails_the_turn_without_running_headless(self):
        results, headless, governed = await self._turns(
            self._executor(evaluator=True), 1, version="kimi, version 2.5.3\n", mode="refuse"
        )
        self.assertEqual(headless, [])
        self.assertEqual(governed, [])
        self.assertEqual(len(results[0]), 1)
        self.assertIsInstance(results[0][0], ExecutorError)
        self.assertIn("2.6.0", results[0][0].message)

    async def test_the_default_switch_is_warn(self):
        self.assertEqual(kimi_executor.KIMI_UNSUPPORTED_POLICY_MODE, "warn")


if __name__ == "__main__":
    unittest.main()
