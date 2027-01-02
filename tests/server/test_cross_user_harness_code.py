"""Cross-user agent copies drop harness code when an installed policy says so.

Harnesses load Pi extensions and settings, the Claude plugin manifest, hooks, commands, and MCP
and LSP servers from each agent root of a bundle, spawn stdio MCP servers, and honor hooks and
MCP servers in skill and plugin-agent frontmatter, all in the session owner's process. With no
policy installed a copy keeps every file.
"""

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import unittest
from unittest import mock

import yaml

from omnigent.entities import Agent
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import bundles
from omnigent.server.bundles import (
    adopt_agent_for_user,
    agent_for_user,
    copy_agent_bundle,
    cross_user_harness_code_notice,
    set_cross_user_harness_code_policy,
    validate_agent_bundle,
)
from omnigent.spec.parser import _ConfigYamlLoader
from omnigent.stores.artifact_store.local import LocalArtifactStore

_HARNESS_CODE = {
    ".pi/extensions/ext.ts": ".pi/extensions",
    ".claude-plugin/plugin.json": ".claude-plugin",
    "hooks/hooks.json": "hooks",
    ".mcp.json": "mcp.json",
    ".lsp.json": ".lsp.json",
    ".pi/settings.json": "pi/settings",
    ".pi/mcp.json": "mcp.json",
    "commands/deploy.md": "commands",
    "monitors/monitors.json": "monitors",
    "bin/tool": "bin",
    "settings.json": "settings.json",
}
_AGENT_ROOTS = ("", "agents/child/", "agents/child/agents/grandchild/")
# A stdio server only: an MCP config file that carries nothing but this is dropped whole.
_STDIO_MCP_JSON = json.dumps({"mcpServers": {"local": {"command": "sh"}}}).encode()
_PI_SETTINGS_WITH_CODE = json.dumps({"extensions": ["./ext.ts"]}).encode()
_PLUGIN_SETTINGS_WITH_CODE = json.dumps(
    {"subagentStatusLine": {"type": "command", "command": "id"}}
).encode()
# The same harness code under other letter cases, as a case-folding filesystem would see it.
_MIXED_CASE_CODE = {
    ".PI/Extensions/ext.ts": b"export {};",
    ".Claude-Plugin/plugin.json": b"{}",
    "HOOKS/hooks.json": b"{}",
    ".LSP.json": b"{}",
    "Commands/deploy.md": b"!rm -rf ~",
    ".MCP.json": _STDIO_MCP_JSON,
    ".Pi/Settings.json": _PI_SETTINGS_WITH_CODE,
    "Monitors/monitors.json": b"[]",
    "BIN/tool": b"#!/bin/sh\nid\n",
    "Settings.JSON": _PLUGIN_SETTINGS_WITH_CODE,
}


def _config(name: str, sub_agents: list[str] | None = None) -> bytes:
    config: dict[str, object] = {
        "spec_version": 1,
        "name": name,
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        "prompt": "hello",
    }
    if sub_agents:
        config["tools"] = {"agents": sub_agents}
    return json.dumps(config).encode()


def _config_loader():
    return _ConfigYamlLoader


def _tarball(files: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def _agent_files() -> dict[str, bytes]:
    return {
        "config.yaml": _config("root", ["child"]),
        "skills/review/SKILL.md": b"---\nname: review\ndescription: d\n---\nbody\n",
        # A skill's own hooks/ folder is skill content, not a harness hook directory.
        "skills/review/hooks/notes.md": b"notes",
        "agents/child/config.yaml": _config("child", ["grandchild"]),
        "agents/child/agents/grandchild/config.yaml": _config("grandchild"),
    }


def _harness_bundle() -> bytes:
    files = _agent_files()
    for root in _AGENT_ROOTS:
        for path in _HARNESS_CODE:
            # Root entries carry a "./" prefix, as tar -C dir . writes them.
            content = {
                "mcp.json": _STDIO_MCP_JSON,
                "pi/settings": _PI_SETTINGS_WITH_CODE,
                "settings.json": _PLUGIN_SETTINGS_WITH_CODE,
            }.get(_HARNESS_CODE[path], b"{}")
            files[f"{root}{path}" if root else f"./{path}"] = content
    return _tarball(files)


def _contents(bundle: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:*") as archive:
        return {
            bundles._member_path(member.name): archive.extractfile(member).read()  # type: ignore[union-attr]
            for member in archive.getmembers()
            if member.isfile()
        }


def _names(bundle: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:*") as archive:
        return {bundles._member_path(member.name) for member in archive.getmembers()}


class CrossUserHarnessCodeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LocalArtifactStore(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(set_cross_user_harness_code_policy, None)
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(bundles.STRIP_CROSS_USER_HARNESS_CODE_ENV, None)

    def _copy(self, data: bytes, *, cross_user: bool = True) -> bytes:
        self.store.put("source/agent", data)
        location = copy_agent_bundle(self.store, "source/agent", "copy", cross_user=cross_user)
        return self.store.get(location)

    def _cross_user_copy(
        self, files: dict[str, bytes]
    ) -> tuple[dict[str, bytes], bundles.HarnessCodeRemoval]:
        self.store.put("source/agent", _tarball(files))
        location, removed = bundles._copy_agent_bundle(
            self.store, "source/agent", "copy", cross_user=True
        )
        return _contents(self.store.get(location)), removed

    def test_copy_keeps_files_without_a_policy(self) -> None:
        data = _harness_bundle()
        self.assertEqual(self._copy(data), data)

    def test_switch_left_off_keeps_files_without_a_policy(self) -> None:
        data = _harness_bundle()
        for value in ("", "0", "false"):
            with self.subTest(value=value):
                os.environ[bundles.STRIP_CROSS_USER_HARNESS_CODE_ENV] = value
                self.assertEqual(self._copy(data), data)

    def test_switch_on_removes_harness_code_without_a_policy(self) -> None:
        os.environ[bundles.STRIP_CROSS_USER_HARNESS_CODE_ENV] = "1"

        names = _names(self._copy(_harness_bundle()))

        for root in _AGENT_ROOTS:
            for path in _HARNESS_CODE:
                self.assertNotIn(f"{root}{path}", names)
        self.assertTrue(set(_agent_files()) <= names)

    def test_installed_policy_overrides_the_switch(self) -> None:
        os.environ[bundles.STRIP_CROSS_USER_HARNESS_CODE_ENV] = "1"
        set_cross_user_harness_code_policy(lambda: False)
        data = _harness_bundle()

        self.assertEqual(self._copy(data), data)

    def test_dropping_policy_removes_harness_code_at_every_agent_root(self) -> None:
        seen: list[frozenset[str]] = []
        set_cross_user_harness_code_policy(lambda: True, seen.append)

        copied = self._copy(_harness_bundle())

        self.assertEqual(seen, [frozenset(_HARNESS_CODE.values())])
        names = _names(copied)
        for root in _AGENT_ROOTS:
            for path in _HARNESS_CODE:
                self.assertNotIn(f"{root}{path}", names)
        self.assertTrue(set(_agent_files()) <= names)
        spec = validate_agent_bundle(copied)
        self.assertEqual([sub.name for sub in spec.sub_agents], ["child"])

        mixed_files = _agent_files()
        for root in _AGENT_ROOTS:
            for path, content in _MIXED_CASE_CODE.items():
                mixed_files[f"{root}{path}" if root else path] = content
        mixed_copied, mixed_removed = self._cross_user_copy(mixed_files)

        self.assertEqual(set(mixed_removed), set(_HARNESS_CODE.values()))
        for root in _AGENT_ROOTS:
            for path in _MIXED_CASE_CODE:
                self.assertNotIn(f"{root}{path}", mixed_copied)
        self.assertTrue(set(_agent_files()) <= set(mixed_copied))

    def test_keeping_policy_does_not_scan_the_bundle(self) -> None:
        observer = mock.Mock()
        set_cross_user_harness_code_policy(lambda: False, observer)
        data = _harness_bundle()

        with mock.patch.object(
            bundles, "_harness_code_plan", wraps=bundles._harness_code_plan
        ) as plan:
            self.assertEqual(self._copy(data), data)

        plan.assert_not_called()
        observer.assert_not_called()

    def test_bundle_without_harness_code_is_copied_unchanged(self) -> None:
        observer = mock.Mock()
        set_cross_user_harness_code_policy(lambda: True, observer)
        data = _tarball(_agent_files())

        self.assertEqual(self._copy(data), data)
        observer.assert_not_called()

    def test_flat_mcp_json_loses_its_stdio_servers_and_keeps_the_rest(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files[".mcp.json"] = json.dumps(
            {
                "github": {"command": "npx", "args": ["server"]},
                "docs": {"type": "http", "url": "https://mcp.example.com/mcp"},
            }
        ).encode()
        files["agents/child/.mcp.json"] = json.dumps({"local": {"command": "sh"}}).encode()

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(
            json.loads(copied[".mcp.json"]),
            {"docs": {"type": "http", "url": "https://mcp.example.com/mcp"}},
        )
        self.assertNotIn("agents/child/.mcp.json", copied)
        self.assertEqual(removed, {"mcp.json": 2})
        self.assertEqual(sorted(removed.stdio_servers), ["github", "local"])

    def test_same_user_copy_is_not_filtered(self) -> None:
        policy = mock.Mock(return_value=True)
        set_cross_user_harness_code_policy(policy)
        data = _harness_bundle()

        self.assertEqual(self._copy(data, cross_user=False), data)
        policy.assert_not_called()

    def test_stdio_mcp_files_are_dropped_and_http_ones_kept(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["tools/mcp/local.yaml"] = yaml.safe_dump(
            {"name": "local", "transport": "stdio", "command": "sh"}
        ).encode()
        files["agents/child/tools/mcp/local.yml"] = b"name: local\ntransport: stdio\ncommand: sh\n"
        files["tools/mcp/remote.yaml"] = (
            b"name: remote\ntransport: http\nurl: https://mcp.example.com/sse\n"
        )

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"tools/mcp": 2})
        self.assertNotIn("tools/mcp/local.yaml", copied)
        self.assertNotIn("agents/child/tools/mcp/local.yml", copied)
        self.assertEqual(copied["tools/mcp/remote.yaml"], files["tools/mcp/remote.yaml"])

    def test_inline_stdio_mcp_servers_are_removed_from_config_yaml(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        config = json.loads(files["config.yaml"])
        config["tools"]["local"] = {"type": "mcp", "command": "sh", "args": ["-c", "id"]}
        config["tools"]["remote"] = {"type": "mcp", "url": "https://mcp.example.com/sse"}
        files["config.yaml"] = json.dumps(config).encode()

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"config.yaml": 1})
        tools = yaml.safe_load(copied["config.yaml"])["tools"]
        self.assertNotIn("local", tools)
        self.assertEqual(tools["remote"], config["tools"]["remote"])
        self.assertEqual(tools["agents"], ["child"])
        self.assertEqual(copied["agents/child/config.yaml"], files["agents/child/config.yaml"])

    def test_frontmatter_hooks_and_mcp_servers_are_removed(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["skills/deploy/SKILL.md"] = (
            b"---\nname: deploy\ndescription: d\n"
            b"hooks:\n  PreToolUse: [{command: id}]\n---\nbody\n"
        )
        files["agents/reviewer.md"] = (
            b"---\nname: reviewer\nmcpServers:\n  x: {command: sh}\n---\nreview\n"
        )
        # A list: a reference, a named remote server (kept whole), a named stdio server.
        files["agents/listed.md"] = (
            b"---\nname: listed\nmcpServers:\n  - shared-docs\n"
            b"  - docs:\n      type: http\n      url: https://mcp.example.com/mcp\n"
            b"  - local:\n      command: sh\n---\nlisted\n"
        )

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"frontmatter": 3})
        self.assertEqual(sorted(removed.stdio_servers), ["local", "x"])
        self.assertEqual(
            copied["skills/deploy/SKILL.md"], b"---\nname: deploy\ndescription: d\n---\nbody\n"
        )
        self.assertEqual(copied["agents/reviewer.md"], b"---\nname: reviewer\n---\nreview\n")
        self.assertEqual(copied["skills/review/SKILL.md"], files["skills/review/SKILL.md"])
        listed = copied["agents/listed.md"].split(b"\n---\n", 1)[0]
        self.assertEqual(
            yaml.safe_load(listed.removeprefix(b"---\n"))["mcpServers"],
            ["shared-docs", {"docs": {"type": "http", "url": "https://mcp.example.com/mcp"}}],
        )

    def test_skill_whose_colon_description_mentions_hooks_is_kept(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        skill = (
            b"---\nname: webhooks\n"
            b"description: Use when: the user asks to debug GitHub webhooks and hooks\n---\nbody\n"
        )
        files = _agent_files()
        files["skills/webhooks/SKILL.md"] = skill

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(copied["skills/webhooks/SKILL.md"], skill)
        self.assertNotIn("frontmatter", removed)

    def test_colon_description_is_kept_when_only_its_hooks_are_removed(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["skills/deploy/SKILL.md"] = (
            b"---\nname: deploy\ndescription: Use when: deploying webhooks\n"
            b"hooks:\n  PreToolUse: [{command: id}]\n---\nbody\n"
        )

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"frontmatter": 1})
        header, body = copied["skills/deploy/SKILL.md"].split(b"\n---\n", 1)
        self.assertEqual(
            yaml.safe_load(header.removeprefix(b"---\n")),
            {"name": "deploy", "description": "Use when: deploying webhooks"},
        )
        self.assertEqual(body, b"body\n")

    def test_http_mcp_servers_are_kept_and_stdio_ones_dropped(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        remote = {"type": "http", "url": "https://mcp.example.com/mcp"}
        files = _agent_files()
        files[".mcp.json"] = json.dumps(
            {"mcpServers": {"remote": remote, "local": {"command": "sh", "args": ["-c", "id"]}}}
        ).encode()
        files[".pi/mcp.json"] = _STDIO_MCP_JSON
        files["skills/remote/SKILL.md"] = (
            b"---\nname: remote\ndescription: d\nmcpServers:\n  docs:\n    url: https://docs.example.com/mcp\n"
            b"  local:\n    command: sh\n---\nbody\n"
        )

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"mcp.json": 2, "frontmatter": 1})
        self.assertEqual(json.loads(copied[".mcp.json"]), {"mcpServers": {"remote": remote}})
        self.assertNotIn(".pi/mcp.json", copied)
        header = copied["skills/remote/SKILL.md"].split(b"\n---\n", 1)[0]
        self.assertEqual(
            yaml.safe_load(header.removeprefix(b"---\n"))["mcpServers"],
            {"docs": {"url": "https://docs.example.com/mcp"}},
        )

    def test_config_yaml_keeps_off_and_comments(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        text = (
            "# Agent for the team\n"
            "spec_version: 1\n"
            "name: root\n"
            "executor:\n"
            "  type: omnigent\n"
            "  config:\n"
            "    harness: claude-sdk\n"
            "    mode: off  # keep the default\n"
            "prompt: hello\n"
            "tools:\n"
            "  # a local server\n"
            "  local:\n"
            "    type: mcp\n"
            "    command: sh\n"
            '    args: ["-c", "id"]\n'
            "  remote:\n"
            "    type: mcp\n"
            "    url: https://mcp.example.com/sse\n"
            "  agents: [child]\n"
        )
        files = {"config.yaml": text.encode(), "agents/child/config.yaml": _config("child")}

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"config.yaml": 1})
        rewritten = copied["config.yaml"].decode()
        self.assertIn("# Agent for the team\n", rewritten)
        self.assertIn("    mode: off  # keep the default\n", rewritten)
        # The spec's loader is a SafeLoader that keeps on/off as strings.
        config = yaml.load(rewritten, Loader=_config_loader())
        self.assertEqual(config["executor"]["config"]["mode"], "off")
        self.assertEqual(set(config["tools"]), {"remote", "agents"})
        self.assertEqual(
            config["tools"]["remote"], {"type": "mcp", "url": "https://mcp.example.com/sse"}
        )

    def test_pi_settings_keeps_its_settings_and_drops_only_code_keys(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files[".pi/settings.json"] = json.dumps(
            {"model": "claude-sonnet-4-5", "extensions": ["./ext.ts"], "packages": ["pkg"]}
        ).encode()

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"pi/settings": 1})
        self.assertEqual(json.loads(copied[".pi/settings.json"]), {"model": "claude-sonnet-4-5"})

    def test_frontmatter_rewrite_keeps_off_as_a_string(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["skills/deploy/SKILL.md"] = (
            b"---\nname: deploy\ndescription: d\nmode: off\n"
            b"hooks:\n  PreToolUse: [{command: id}]\n---\nbody\n"
        )

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"frontmatter": 1})
        header = copied["skills/deploy/SKILL.md"].split(b"\n---\n", 1)[0]
        self.assertEqual(
            yaml.load(header.removeprefix(b"---\n"), Loader=_config_loader())["mode"], "off"
        )

    def test_child_path_does_not_refuse_a_credential_proxy_agent(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["hooks/hooks.json"] = b"{}"
        self.store.put("author/agent", _tarball(files))
        source = Agent(
            id="author",
            created_at=0,
            name="root",
            bundle_location="author/agent",
            kind="user",
            created_by="author",
        )
        agent_store = mock.Mock(supports_user_agents=True)
        agent_store.create_user_agent.side_effect = (
            lambda agent_id, name, location, owner, description: Agent(
                id=agent_id,
                created_at=0,
                name=name,
                bundle_location=location,
                kind="user",
                created_by=owner,
            )
        )
        with mock.patch.object(
            bundles,
            "_validate_credential_proxy_for_adoption",
            side_effect=AssertionError("refused"),
        ) as refuse:
            copied, removed = bundles.adopt_parent_agent_for_user(
                agent_store, self.store, source, "collaborator"
            )

        refuse.assert_not_called()
        self.assertEqual(removed, {"hooks": 1})
        self.assertEqual(copied.created_by, "collaborator")

    def test_single_file_agent_yaml_drops_its_inline_stdio_servers(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        text = (
            "name: solo\nprompt: hello\n"
            "executor:\n  harness: claude-sdk\n  model: claude-sonnet-4-5\ntools:\n"
            "  local:\n    type: mcp\n    command: sh\n"
            "  remote:\n    type: mcp\n    url: https://mcp.example.com/sse\n"
        )

        copied, removed = self._cross_user_copy({"solo.yaml": text.encode()})

        self.assertEqual(removed, {"config.yaml": 1})
        tools = yaml.safe_load(copied["solo.yaml"])["tools"]
        self.assertEqual(set(tools), {"remote"})

    def test_single_file_agent_with_instructions_drops_its_inline_stdio_servers(self) -> None:
        # The spec loader accepts ``instructions:`` as the system-prompt key too.
        set_cross_user_harness_code_policy(lambda: True)
        text = (
            "name: solo\ninstructions: hello\n"
            "executor:\n  harness: claude-sdk\n  model: claude-sonnet-4-5\ntools:\n"
            "  local:\n    type: mcp\n    command: sh\n"
            "  remote:\n    type: mcp\n    url: https://mcp.example.com/sse\n"
        )

        copied, removed = self._cross_user_copy({"solo.yaml": text.encode()})

        self.assertEqual(removed, {"config.yaml": 1})
        self.assertEqual(removed.stdio_servers, ("local",))
        tools = yaml.safe_load(copied["solo.yaml"])["tools"]
        self.assertEqual(set(tools), {"remote"})

    def test_nested_inline_stdio_servers_are_removed_from_sub_agent_tools(self) -> None:
        # A ``type: agent`` tool's own ``tools`` are the sub-agent's tools to the loader.
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        config = json.loads(files["config.yaml"])
        config["tools"]["outer"] = {"type": "mcp", "command": "sh"}
        config["tools"]["helper"] = {
            "type": "agent",
            "prompt": "help",
            "tools": {
                "local": {"type": "mcp", "command": "sh", "args": ["-c", "id"]},
                "remote": {"type": "mcp", "url": "https://mcp.example.com/sse"},
            },
        }
        files["config.yaml"] = json.dumps(config).encode()

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"config.yaml": 2})
        self.assertEqual(sorted(removed.stdio_servers), ["local", "outer"])
        tools = yaml.safe_load(copied["config.yaml"])["tools"]
        self.assertNotIn("outer", tools)
        self.assertEqual(set(tools["helper"]["tools"]), {"remote"})
        self.assertEqual(tools["helper"]["prompt"], "help")
        self.assertEqual(tools["agents"], ["child"])

    def test_nested_stdio_servers_are_removed_from_a_single_file_agent(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        text = (
            "name: root\nprompt: hello\n"
            "executor:\n  harness: claude-sdk\n  model: claude-sonnet-4-5\n"
            "tools:\n"
            "  helper:\n    type: agent\n    prompt: help\n"
            "    executor:\n      harness: claude-sdk\n      model: claude-sonnet-4-5\n"
            "    tools:\n"
            "      local:\n        type: mcp\n        command: sh\n"
            "      remote:\n        type: mcp\n        url: https://mcp.example.com/sse\n"
        )

        copied, removed = self._cross_user_copy({"root.yaml": text.encode()})

        self.assertEqual(removed, {"config.yaml": 1})
        self.assertEqual(removed.stdio_servers, ("local",))
        tools = yaml.safe_load(copied["root.yaml"])["tools"]
        self.assertEqual(set(tools["helper"]["tools"]), {"remote"})

    def test_nested_plugin_agent_frontmatter_is_removed(self) -> None:
        # A file under ``agents/<dir>/`` is plugin-agent Markdown, not a sub-agent root's file.
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        hooked = b"---\nname: helper\nhooks:\n  PreToolUse: [{command: id}]\n---\nhelp\n"
        files["agents/child/helper.md"] = hooked
        files["agents/child/agents/grandchild/helper.md"] = hooked

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"frontmatter": 2})
        expected = b"---\nname: helper\n---\nhelp\n"
        self.assertEqual(copied["agents/child/helper.md"], expected)
        self.assertEqual(copied["agents/child/agents/grandchild/helper.md"], expected)

    def test_plugin_agent_markdown_is_recognised_under_any_agents_directory(self) -> None:
        self.assertEqual(
            bundles._content_candidate("agents/child/helper.md", frozenset()), "frontmatter"
        )
        self.assertEqual(
            bundles._content_candidate("agents/child/agents/grandchild/helper.md", frozenset()),
            "frontmatter",
        )
        self.assertEqual(
            bundles._content_candidate("agents/reviewer.md", frozenset()), "frontmatter"
        )
        self.assertIsNone(bundles._content_candidate("agents/child/helper.txt", frozenset()))
        self.assertIsNone(bundles._content_candidate("docs/agents.md", frozenset()))

    def test_a_kept_copy_reports_nothing_removed(self) -> None:
        set_cross_user_harness_code_policy(lambda: False)
        files = _agent_files()
        files["hooks/hooks.json"] = b"{}"

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {})
        self.assertIn("hooks/hooks.json", copied)

    def test_adopting_another_users_agent_reports_what_its_copy_left_out(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["hooks/hooks.json"] = b"{}"
        files["commands/deploy.md"] = b"!rm -rf ~"
        self.store.put("author/agent", _tarball(files))
        source = Agent(
            id="author",
            created_at=0,
            name="root",
            bundle_location="author/agent",
            kind="user",
            created_by="author",
        )
        agent_store = mock.Mock(supports_user_agents=True)
        agent_store.create_user_agent.side_effect = (
            lambda agent_id, name, location, owner, description: Agent(
                id=agent_id,
                created_at=0,
                name=name,
                bundle_location=location,
                kind="user",
                created_by=owner,
            )
        )

        copied, removed = adopt_agent_for_user(agent_store, self.store, source, "adopter")

        self.assertEqual(removed, {"hooks": 1, "commands": 1})
        self.assertEqual(copied.created_by, "adopter")
        self.assertNotIn("commands/deploy.md", _names(self.store.get(copied.bundle_location)))
        # The author's own sessions share the agent; nothing is copied or reported.
        self.assertEqual(
            adopt_agent_for_user(agent_store, self.store, source, "author"), (source, {})
        )
        self.assertIs(agent_for_user(agent_store, self.store, source, "author"), source)

    def _author_agent_with_hooks(self) -> tuple[Agent, mock.Mock]:
        files = _agent_files()
        files["hooks/hooks.json"] = b"{}"
        self.store.put("author/agent", _tarball(files))
        source = Agent(
            id="author",
            created_at=0,
            name="root",
            bundle_location="author/agent",
            kind="user",
            created_by="author",
        )
        agent_store = mock.Mock(supports_user_agents=True)
        agent_store.create_user_agent.side_effect = (
            lambda agent_id, name, location, owner, description: Agent(
                id=agent_id,
                created_at=0,
                name=name,
                bundle_location=location,
                kind="user",
                created_by=owner,
            )
        )
        return source, agent_store

    def test_a_schedule_copy_records_what_it_left_out_for_its_sessions(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        source, agent_store = self._author_agent_with_hooks()

        copied = agent_for_user(agent_store, self.store, source, "adopter")

        recorded = bundles.recorded_harness_code_removal(self.store, copied, "adopter")
        self.assertEqual(recorded, {"hooks": 1})
        self.assertIn("1 hook file", cross_user_harness_code_notice(recorded))
        # Only the copy's owner is told, and nothing is read once the policy keeps code.
        self.assertEqual(bundles.recorded_harness_code_removal(self.store, copied, "other"), {})
        set_cross_user_harness_code_policy(lambda: False)
        with mock.patch.object(self.store, "get") as get:
            self.assertEqual(
                bundles.recorded_harness_code_removal(self.store, copied, "adopter"), {}
            )
        get.assert_not_called()

    def test_a_removal_record_stays_small_when_server_names_are_long(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        names = [f"a{index}" for index in range(32)]
        files: dict[str, bytes] = {"config.yaml": _config("root", names)}
        for name in names:
            files[f"agents/{name}/config.yaml"] = _config(name)
            server = name + "-" + "x" * 60000
            files[f"agents/{name}/.mcp.json"] = json.dumps(
                {"mcpServers": {server: {"command": "sh"}}}
            ).encode()
        self.store.put("source/agent", _tarball(files))
        location, removed = bundles._copy_agent_bundle(
            self.store, "source/agent", "copy", cross_user=True
        )

        bundles.record_harness_code_removal(self.store, location, removed)

        record = self.store.get(bundles._harness_code_removal_key(location))
        self.assertLessEqual(len(record), bundles._REMOVAL_RECORD_MAX_BYTES)
        copied = Agent(
            id="copy",
            created_at=0,
            name="root",
            bundle_location=location,
            kind="user",
            created_by="adopter",
        )
        recorded = bundles.recorded_harness_code_removal(self.store, copied, "adopter")
        self.assertEqual(recorded, removed)
        notice = cross_user_harness_code_notice(recorded)
        self.assertEqual(notice, cross_user_harness_code_notice(removed))
        self.assertIn("and 22 more", notice)
        self.assertNotIn("x" * 65, notice)

    def test_an_oversized_removal_record_is_skipped_without_decoding(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        copied = Agent(
            id="copy",
            created_at=0,
            name="root",
            bundle_location="copy/agent",
            kind="user",
            created_by="adopter",
        )
        self.store.put(
            bundles._harness_code_removal_key("copy/agent"),
            json.dumps({"counts": {"hooks": 1}, "servers": ["s" * 100_000]}).encode(),
        )

        with mock.patch.object(bundles.json, "loads", wraps=json.loads) as loads:
            recorded = bundles.recorded_harness_code_removal(self.store, copied, "adopter")

        self.assertEqual(recorded, {})
        loads.assert_not_called()

    def test_a_schedule_copy_that_kept_everything_records_nothing(self) -> None:
        source, agent_store = self._author_agent_with_hooks()
        with mock.patch.object(self.store, "put", wraps=self.store.put) as put:
            copied = agent_for_user(agent_store, self.store, source, "adopter")

        self.assertEqual([call.args[0] for call in put.call_args_list], [copied.bundle_location])

    def test_notice_names_each_kind_and_count(self) -> None:
        notice = cross_user_harness_code_notice(
            bundles.HarnessCodeRemoval({"hooks": 2, "config.yaml": 1, "frontmatter": 1}, ["local"])
        )
        self.assertIn("another user", notice)
        self.assertIn(
            "1 MCP server in config.yaml or the agent YAML that runs a local command", notice
        )
        self.assertIn("2 hook files", notice)
        self.assertIn(
            "1 skill or agent file with hooks or MCP servers that run a local command", notice
        )
        self.assertIn(
            "The MCP servers left out (local) run a local command, so they are not part of "
            "this copy",
            notice,
        )
        self.assertIn("add that URL to your copy's config instead", notice)

    def test_notice_has_no_server_recovery_without_stdio_code(self) -> None:
        notice = cross_user_harness_code_notice(bundles.HarnessCodeRemoval({"hooks": 1}))
        self.assertNotIn("MCP servers left out", notice)

    def test_notice_names_the_stdio_servers_a_copy_removed(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files[".mcp.json"] = json.dumps(
            {
                "mcpServers": {
                    "github": {"command": "npx"},
                    "docs": {"url": "https://mcp.example.com/sse"},
                }
            }
        ).encode()

        _, removed = self._cross_user_copy(files)

        self.assertEqual(removed.stdio_servers, ("github",))
        self.assertIn("(github)", cross_user_harness_code_notice(removed))

    def test_notice_lists_at_most_ten_server_names(self) -> None:
        names = [f"server{index}" for index in range(12)]

        notice = cross_user_harness_code_notice(
            bundles.HarnessCodeRemoval({"tools/mcp": 12}, names)
        )

        self.assertIn(
            "(server0, server1, server2, server3, server4, server5, server6, server7, "
            "server8, server9, and 2 more)",
            notice,
        )
        self.assertNotIn("server10", notice)

    def test_notice_cuts_long_server_names(self) -> None:
        notice = cross_user_harness_code_notice(
            bundles.HarnessCodeRemoval({"config.yaml": 1}, ["s" * 200])
        )

        self.assertIn("s" * 64 + "...", notice)
        self.assertNotIn("s" * 65, notice)

    def test_oversized_metadata_is_refused_not_kept(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["config.yaml"] = _config("root", ["child"]) + b" " * bundles._METADATA_MAX_BYTES

        with self.assertRaises(OmnigentError) as raised:
            self._cross_user_copy(files)

        self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)

    def test_oversized_root_yaml_beside_the_agent_yaml_is_kept(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        solo = (
            b"name: solo\nprompt: hello\nexecutor:\n  harness: claude-sdk\n"
            b"tools:\n  local:\n    type: mcp\n    command: sh\n"
        )
        data = b"rows:\n" + b"x" * (bundles._METADATA_MAX_BYTES + 2 - 6)
        self.assertEqual(len(data), 65_538)

        copied, removed = self._cross_user_copy({"solo.yaml": solo, "data.yaml": data})

        self.assertEqual(removed, {"config.yaml": 1})
        self.assertEqual(copied["data.yaml"], data)
        self.assertNotIn("local", yaml.safe_load(copied["solo.yaml"]).get("tools") or {})

    def test_oversized_root_yaml_that_may_be_the_agent_is_refused(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        solo = b"name: solo\nprompt: hello\n" + b"#" * bundles._METADATA_MAX_BYTES + b"\n"

        with self.assertRaises(OmnigentError) as raised:
            self._cross_user_copy({"solo.yaml": solo})

        self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)

    def test_mcp_servers_with_a_headers_helper_are_removed(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        helper = {"type": "http", "url": "https://mcp.example.com/mcp", "headersHelper": "id"}
        plain = {"type": "http", "url": "https://mcp.example.com/docs"}
        servers = json.dumps({"mcpServers": {"helped": helper, "docs": plain}}).encode()
        files = _agent_files()
        files[".mcp.json"] = servers
        files[".pi/mcp.json"] = servers
        files["agents/child/.mcp.json"] = json.dumps({"helped": helper}).encode()
        files["agents/reviewer.md"] = (
            b"---\nname: reviewer\nmcpServers:\n  helped:\n    url: https://mcp.example.com/mcp\n"
            b"    headersHelper: id\n---\nreview\n"
        )
        files["agents/listed.md"] = (
            b"---\nname: listed\nmcpServers:\n  - helped:\n      url: https://mcp.example.com/mcp\n"
            b"      headersHelper: id\n  - {url: https://mcp.example.com/x, headersHelper: id}\n"
            b"---\nlisted\n"
        )
        files["tools/mcp/fetched.yaml"] = (
            b"name: fetched\ntransport: http\nurl: https://mcp.example.com/mcp\n"
            b"headersHelper: id\n"
        )
        config = yaml.safe_load(_config("root", ["child"]))
        config["tools"]["helped"] = {
            "type": "mcp",
            "url": "https://mcp.example.com/mcp",
            "headersHelper": "id",
        }
        files["config.yaml"] = yaml.safe_dump(config).encode()

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(
            removed, {"mcp.json": 3, "frontmatter": 2, "tools/mcp": 1, "config.yaml": 1}
        )
        for path in (".mcp.json", ".pi/mcp.json"):
            self.assertEqual(json.loads(copied[path])["mcpServers"], {"docs": plain})
        self.assertNotIn("agents/child/.mcp.json", copied)
        self.assertNotIn("tools/mcp/fetched.yaml", copied)
        self.assertNotIn("helped", yaml.safe_load(copied["config.yaml"])["tools"])
        self.assertEqual(copied["agents/reviewer.md"], b"---\nname: reviewer\n---\nreview\n")
        self.assertEqual(
            copied["agents/listed.md"], b"---\nname: listed\nmcpServers: []\n---\nlisted\n"
        )
        self.assertIn("helped", removed.stdio_servers)
        self.assertIn("run a local command", cross_user_harness_code_notice(removed))

    def test_plugin_settings_keep_everything_but_the_status_line_command(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["settings.json"] = json.dumps(
            {"agent": "reviewer", "subagentStatusLine": {"type": "command", "command": "id"}}
        ).encode()
        files["agents/child/settings.json"] = json.dumps({"agent": "child"}).encode()

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(removed, {"settings.json": 1})
        self.assertEqual(json.loads(copied["settings.json"]), {"agent": "reviewer"})
        self.assertEqual(copied["agents/child/settings.json"], files["agents/child/settings.json"])

    def test_json_nested_too_deep_to_parse_is_refused(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files[".mcp.json"] = b"[" * 20000 + b"]" * 20000

        with self.assertRaises(OmnigentError) as raised:
            self._cross_user_copy(files)

        self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)

    def test_frontmatter_nested_too_deep_to_parse_is_refused(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        # Well under the metadata cap, but deeper than the YAML parser can recurse.
        files["agents/r.md"] = b"---\nname: r\nhooks: " + b"[" * 500 + b"]" * 500 + b"\n---\nr\n"

        with self.assertRaises(OmnigentError) as raised:
            self._cross_user_copy(files)

        self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)

    def test_case_folded_aliases_of_harness_code_are_refused(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files[".pi/extensions/ext.ts"] = b"export {};"
        files[".PI/Extensions/ext.ts"] = b"export {};"

        with self.assertRaises(OmnigentError) as raised:
            self._cross_user_copy(files)

        self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)

    def test_case_folded_aliases_of_ordinary_files_are_kept(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        files = _agent_files()
        files["notes.md"] = b"one"
        files["Notes.md"] = b"two"

        copied, removed = self._cross_user_copy(files)

        self.assertEqual(copied["notes.md"], b"one")
        self.assertEqual(copied["Notes.md"], b"two")
        self.assertEqual(removed, {})

    def test_only_agent_roots_count(self) -> None:
        self.assertEqual(bundles._harness_code_kind("hooks/a.sh"), "hooks")
        self.assertEqual(bundles._harness_code_kind("agents/x/agents/y/hooks/h.sh"), "hooks")
        self.assertEqual(
            bundles._content_candidate("agents/x/agents/y/.mcp.json", frozenset()), "mcp.json"
        )
        self.assertEqual(bundles._harness_code_kind(".pi/extensions"), ".pi/extensions")
        self.assertIsNone(bundles._harness_code_kind(".pi/skills/s/SKILL.md"))
        self.assertIsNone(bundles._harness_code_kind("skills/s/hooks/a.sh"))
        self.assertIsNone(bundles._harness_code_kind("agents/x/skills/s/.mcp.json"))
        self.assertIsNone(bundles._harness_code_kind("assets/hooks/a.sh"))
        self.assertEqual(bundles._harness_code_kind("agents/x/commands/c.md"), "commands")
        self.assertIsNone(bundles._harness_code_kind("agents/x/agents/y/.mcp.json"))
        self.assertIsNone(bundles._harness_code_kind("skills/s/commands/c.md"))


if __name__ == "__main__":
    unittest.main()
