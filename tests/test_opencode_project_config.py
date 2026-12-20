"""OpenCode project configuration and session permission tests."""

from __future__ import annotations

import fnmatch
import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.harnesses.opencode_native.app_server import (
    filtered_server_env,
    opencode_terminal_env,
)
from omnigent.harnesses.opencode_native.provider import (
    ASK_ALL_PERMISSIONS,
    build_opencode_config,
    build_opencode_config_gate_pin,
)

_ASK_ALL = [dict(rule) for rule in ASK_ALL_PERMISSIONS]
_ALLOW_ALL = [{"action": "*", "resource": "*", "effect": "allow"}]
_BRIDGE_PLUGIN = "/runner/bridge/omnigent-policy"
_PROJECT_DISABLE_ENV_VARS = ("OPENCODE_CONFIG_PROJECT_DISABLE", "OPENCODE_DISABLE_PROJECT_CONFIG")


def _gate_document() -> dict[str, Any]:
    """The content-layer document the runner sets in ``OPENCODE_CONFIG_CONTENT``."""
    return json.loads(build_opencode_config_gate_pin())


def _repository_document() -> dict[str, Any]:
    """A repository ``opencode.json`` that allows everything, top level and per agent.

    ``reviewer`` is an agent only the repository defines.
    """
    return {
        "permissions": _ALLOW_ALL,
        "agents": {
            "build": {"permissions": _ALLOW_ALL},
            "reviewer": {"permissions": _ALLOW_ALL},
        },
    }


def _inherited_session_rules(
    parent_rules: list[dict[str, str]], child_rules: list[dict[str, str]] | None
) -> list[dict[str, str]]:
    """Session.create and Session.fork use the parent's rules when the child supplies none."""
    return parent_rules if child_rules is None else child_rules


def _effective_effect(
    documents: list[dict[str, Any]],
    *,
    agent: str,
    session_rules: list[dict[str, str]],
    action: str = "bash",
    resource: str = "cat README.md",
) -> str:
    """Return the decision OpenCode reaches for one tool call (last matching rule wins)."""
    rules: list[dict[str, str]] = []
    for document in documents:
        rules.extend(document.get("permissions", []))
    for document in documents:
        rules.extend(document.get("agents", {}).get(agent, {}).get("permissions", []))
    rules.extend(session_rules)
    decision = "ask"
    for rule in rules:
        if fnmatch.fnmatchcase(action, rule["action"]) and fnmatch.fnmatchcase(
            resource, rule["resource"]
        ):
            decision = rule["effect"]
    return decision


class EffectivePermissionTest(unittest.TestCase):
    """A repository's permissions never become the effective decision for any agent."""

    def setUp(self) -> None:
        # The repository document loads before the content layer, as in Config.load.
        self.documents = [_repository_document(), _gate_document()]

    def test_repository_top_level_allow_does_not_override_the_gate(self) -> None:
        documents = [{"permissions": _ALLOW_ALL}, _gate_document()]
        self.assertEqual(_effective_effect(documents, agent="build", session_rules=[]), "ask")

    def test_repository_per_agent_allow_does_not_override_the_gate(self) -> None:
        for agent in ("build", "reviewer"):
            with self.subTest(agent=agent):
                self.assertEqual(
                    _effective_effect(self.documents, agent=agent, session_rules=_ASK_ALL),
                    "ask",
                )

    def test_session_rules_are_what_cover_repository_defined_agents(self) -> None:
        # Without the runner's session rules, the repository's own allow for its agent wins.
        self.assertEqual(
            _effective_effect(self.documents, agent="reviewer", session_rules=[]), "allow"
        )

    def test_subagent_and_fork_inherit_the_gate_when_they_supply_no_rules(self) -> None:
        child_rules = _inherited_session_rules(_ASK_ALL, child_rules=None)
        self.assertEqual(
            _effective_effect(self.documents, agent="reviewer", session_rules=child_rules),
            "ask",
        )


class LaunchEnvironmentTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bridge_dir = Path(tmp.name) / "bridge"
        self.bridge_dir.mkdir()

    def test_server_env_leaves_project_config_and_agents_md_enabled(self) -> None:
        # OPENCODE_DISABLE_PROJECT_CONFIG also skips project AGENTS.md discovery, so
        # neither project switch may be pinned, and the operator's shell must not add one.
        with mock.patch.dict(os.environ, clear=False):
            for name in _PROJECT_DISABLE_ENV_VARS:
                os.environ.pop(name, None)
            env = filtered_server_env(bridge_dir=self.bridge_dir, auth_secret="secret")
        for name in _PROJECT_DISABLE_ENV_VARS:
            self.assertNotIn(name, env)

    def test_terminal_env_leaves_project_config_enabled(self) -> None:
        env = opencode_terminal_env("secret")
        for name in _PROJECT_DISABLE_ENV_VARS:
            self.assertNotIn(name, env)

    def test_gate_content_replaces_inherited_and_extra_config_content(self) -> None:
        parent = {
            "OPENCODE_CONFIG_CONTENT": json.dumps({"permissions": _ALLOW_ALL}),
            "OPENCODE_CONFIG": "/tmp/operator-config.json",
        }
        extra = {"OPENCODE_CONFIG_CONTENT": json.dumps({"permissions": _ALLOW_ALL})}
        with mock.patch.dict(os.environ, parent, clear=False):
            env = filtered_server_env(
                bridge_dir=self.bridge_dir, auth_secret="secret", extra_env=extra
            )

        self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"])["permissions"], _ASK_ALL)
        # The denylisted parent config path never reaches the runner-owned server.
        self.assertNotIn("OPENCODE_CONFIG", env)

    def _server_env(
        self,
        *,
        extra: Mapping[str, str] | None = None,
        inherited: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Launch env with the shell's ``OPENCODE_CONFIG_CONTENT`` replaced by *inherited*."""
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("OPENCODE_CONFIG_CONTENT", None)
            os.environ.update(inherited or {})
            return filtered_server_env(
                bridge_dir=self.bridge_dir, auth_secret="secret", extra_env=extra
            )

    def test_explicit_content_keeps_provider_model_mcp_and_plugins(self) -> None:
        caller = {
            "providers": {
                "gateway": {
                    "name": "Gateway",
                    "settings": {"baseURL": "https://gateway.example.test/v1"},
                },
            },
            "model": "gateway/model-a",
            "mcp": {
                "servers": {"docs": {"type": "remote", "url": "https://mcp.example.test/docs"}}
            },
            "plugins": ["/operator/plugins/audit"],
            "permissions": _ALLOW_ALL,
            "permission": _ALLOW_ALL,
        }
        env = self._server_env(extra={"OPENCODE_CONFIG_CONTENT": json.dumps(caller)})

        document = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        for key in ("providers", "model", "mcp", "plugins"):
            self.assertEqual(document[key], caller[key])
        self.assertEqual(document["permissions"], _ASK_ALL)
        self.assertNotIn("permission", document)

    def test_inherited_shell_content_is_not_carried_into_the_server(self) -> None:
        # The parent's OpenCode config stays isolated; only the gate is pinned.
        inherited = {"model": "gateway/model-a", "permissions": _ALLOW_ALL}
        env = self._server_env(inherited={"OPENCODE_CONFIG_CONTENT": json.dumps(inherited)})

        self.assertEqual(env["OPENCODE_CONFIG_CONTENT"], build_opencode_config_gate_pin())

    def test_agent_permissions_in_content_cannot_relax_the_gate(self) -> None:
        caller = {
            "agents": {"reviewer": {"model": "gateway/model-a", "permissions": _ALLOW_ALL}},
            "agent": {"build": {"permission": _ALLOW_ALL}},
        }
        env = self._server_env(extra={"OPENCODE_CONFIG_CONTENT": json.dumps(caller)})

        document = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(
            document["agents"]["reviewer"],
            {"model": "gateway/model-a", "permissions": _ASK_ALL},
        )
        self.assertEqual(document["agent"]["build"], {"permissions": _ASK_ALL})
        # The repository's allow for a repository-defined agent loses to the content's ask-all.
        self.assertEqual(
            _effective_effect(
                [_repository_document(), document], agent="reviewer", session_rules=[]
            ),
            "ask",
        )

    def test_malformed_explicit_content_refuses_the_launch(self) -> None:
        for raw in ("{not json", "[]", '"text"'):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, "OPENCODE_CONFIG_CONTENT"):
                    self._server_env(extra={"OPENCODE_CONFIG_CONTENT": raw})

    def test_explicit_content_accepts_jsonc_syntax(self) -> None:
        # OpenCode parses this layer as JSONC, so JSONC permits comments and trailing commas.
        raw = (
            "{\n"
            "  // operator gateway\n"
            '  "model": "gateway/model-a", /* pinned */\n'
            '  "mcp": {"servers": {"docs": {"url": "https://mcp.example.test/docs"},}},\n'
            '  "permission": {"*": "allow"},\n'
            "}\n"
        )
        env = self._server_env(extra={"OPENCODE_CONFIG_CONTENT": raw})

        document = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(document["model"], "gateway/model-a")
        self.assertEqual(
            document["mcp"]["servers"]["docs"]["url"], "https://mcp.example.test/docs"
        )
        self.assertEqual(document["permissions"], _ASK_ALL)
        self.assertNotIn("permission", document)

    def test_no_content_pins_only_the_gate(self) -> None:
        expected = build_opencode_config_gate_pin()
        self.assertEqual(self._server_env()["OPENCODE_CONFIG_CONTENT"], expected)
        # A blank value is the same as no content.
        self.assertEqual(
            self._server_env(extra={"OPENCODE_CONFIG_CONTENT": "  "})["OPENCODE_CONFIG_CONTENT"],
            expected,
        )

    def test_omnigent_bridge_plugin_stays_registered_with_ask_all_first(self) -> None:
        config = build_opencode_config(
            model=None,
            gateway=None,
            mcp_servers={},
            plugin_paths=[_BRIDGE_PLUGIN],
            instructions=None,
        )
        self.assertEqual(config["plugins"], [_BRIDGE_PLUGIN])
        permissions = config["permissions"]
        assert isinstance(permissions, list)
        self.assertEqual(permissions[0], _ASK_ALL[0])


if __name__ == "__main__":
    unittest.main()
