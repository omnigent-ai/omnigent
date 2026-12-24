"""Guard tests for the opencode-native policy fallback headers file.

The opencode-native policy plugin's fallback request headers carry the runner's
bearer. They are written to a 0600 file in the bridge directory, never put in
the environment ``opencode serve`` and the agent's shell inherit.
"""

from __future__ import annotations

import inspect
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from omnigent import cli
from omnigent.harnesses.opencode_native import bridge as opencode_bridge
from omnigent.host import connect
from omnigent.runner.native import orchestration

RELAY_ONLY_ENV_VAR = "OMNIGENT_OPENCODE_POLICY_RELAY_ONLY"


class PolicyHeadersFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bridge_dir = Path(self._tmp.name) / "bridge"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_headers_are_written_owner_only(self) -> None:
        headers = {"Authorization": "Bearer test-token", "X-Org-Id": "123"}
        path = opencode_bridge.write_opencode_policy_headers(self.bridge_dir, headers)
        self.assertEqual(path, self.bridge_dir / opencode_bridge.POLICY_HEADERS_FILE)
        self.assertEqual(json.loads(path.read_text()), headers)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.bridge_dir.stat().st_mode) & 0o077, 0)

    def test_no_headers_removes_an_earlier_file(self) -> None:
        path = opencode_bridge.write_opencode_policy_headers(
            self.bridge_dir, {"Authorization": "x"}
        )
        self.assertTrue(path.exists())
        opencode_bridge.write_opencode_policy_headers(self.bridge_dir, None)
        self.assertFalse(path.exists())
        opencode_bridge.write_opencode_policy_headers(self.bridge_dir, {})
        self.assertFalse(path.exists())

    def test_rewrite_replaces_the_previous_headers(self) -> None:
        opencode_bridge.write_opencode_policy_headers(self.bridge_dir, {"Authorization": "old"})
        path = opencode_bridge.write_opencode_policy_headers(
            self.bridge_dir, {"Authorization": "new"}
        )
        self.assertEqual(json.loads(path.read_text()), {"Authorization": "new"})
        self.assertEqual(
            [p.name for p in self.bridge_dir.iterdir()], [opencode_bridge.POLICY_HEADERS_FILE]
        )


class PolicyPluginGuardTest(unittest.TestCase):
    """Structural guards on the generated plugin; the JS is not executed here."""

    def test_plugin_reads_headers_from_the_file_only(self) -> None:
        source = opencode_bridge._OPENCODE_POLICY_PLUGIN_JS
        self.assertIn("process.env.OMNIGENT_POLICY_HEADERS_FILE", source)
        self.assertNotIn("process.env.OMNIGENT_POLICY_HEADERS ", source)
        self.assertNotIn("process.env.OMNIGENT_POLICY_HEADERS)", source)

    def test_headers_are_loaded_once_at_plugin_load(self) -> None:
        # A rewrite of policy_headers.json by the agent after load must have no effect,
        # so evaluate() must use the copy taken at load and never re-read the file.
        source = opencode_bridge._OPENCODE_POLICY_PLUGIN_JS
        self.assertIn("const POLICY_HEADERS = loadPolicyHeaders()", source)
        self.assertIn("...POLICY_HEADERS }", source)
        self.assertNotIn("policyHeaders()", source)

    def test_unreadable_provisioned_headers_fail_closed(self) -> None:
        # A provisioned file that cannot be read must deny, not send an unauthenticated
        # request whose 401 the plugin would read as ALLOW.
        source = opencode_bridge._OPENCODE_POLICY_PLUGIN_JS
        self.assertIn("return null", source)
        self.assertIn("POLICY_HEADERS === null", source)
        self.assertIn("return { result: DENY", source)

    def test_provisioned_headers_without_authorization_fail_closed(self) -> None:
        # An empty or bearer-less provisioned file is invalid, not "no credentials":
        # it must load as null so the plugin denies instead of sending a 401-bound request.
        source = opencode_bridge._OPENCODE_POLICY_PLUGIN_JS
        self.assertIn('typeof d.Authorization === "string" && d.Authorization', source)

    def test_runner_sets_the_path_only_when_headers_exist(self) -> None:
        source = inspect.getsource(orchestration)
        self.assertNotIn('policy_env["OMNIGENT_POLICY_HEADERS"]', source)
        self.assertIn(
            'if _policy_headers:\n                policy_env["OMNIGENT_POLICY_HEADERS_FILE"]',
            source,
        )


class PolicyRelayOnlyTest(unittest.TestCase):
    """With the relay-only switch on, no fallback bearer is provisioned.

    The agent's shell runs as the runner's uid, so a 0600 headers file is still readable to it.
    """

    def test_plugin_denies_without_the_relay_when_it_is_required(self) -> None:
        source = opencode_bridge._OPENCODE_POLICY_PLUGIN_JS
        self.assertIn(
            'const REQUIRE_RELAY = process.env.OMNIGENT_POLICY_REQUIRE_RELAY === "1"', source
        )
        self.assertIn("if (!relay && REQUIRE_RELAY) {", source)
        # The check precedes the fallback request, whose 401 would otherwise read as ALLOW.
        self.assertLess(
            source.index("if (!relay && REQUIRE_RELAY)"), source.index("const url = relay")
        )

    def test_runner_provisions_no_bearer_with_the_switch_on(self) -> None:
        source = inspect.getsource(orchestration)
        relay_only = source[
            source.index('if os.environ.get("OMNIGENT_OPENCODE_POLICY_RELAY_ONLY"') :
        ]
        relay_only = relay_only[: relay_only.index("        else:")]
        self.assertIn("write_opencode_policy_headers(bridge_dir, None)", relay_only)
        self.assertIn('policy_env["OMNIGENT_POLICY_REQUIRE_RELAY"] = "1"', relay_only)
        self.assertNotIn("OMNIGENT_POLICY_HEADERS_FILE", relay_only)
        self.assertNotIn("_make_auth_token_factory", relay_only)

    def test_switch_removes_a_headers_file_from_an_earlier_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge_dir = Path(tmp) / "bridge"
            path = opencode_bridge.write_opencode_policy_headers(
                bridge_dir, {"Authorization": "Bearer x"}
            )
            opencode_bridge.write_opencode_policy_headers(bridge_dir, None)
            self.assertFalse(path.exists())


class RelayOnlySwitchReachesRunnerTest(unittest.TestCase):
    """The relay-only switch survives the host daemon and runner env filters.

    The runner reads the switch at launch, so it must pass both environment
    allowlists without OMNIGENT_RUNNER_ENV_PASSTHROUGH.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _runner_env(self, base_env: dict[str, str]) -> dict[str, str]:
        with mock.patch("omnigent.onboarding.provider_config.load_config", return_value={}):
            return connect._build_runner_env(
                base_env,
                server_url="https://example.invalid",
                runner_id="runner-test",
                binding_token="binding-token",
                workspace=self._tmp.name,
                parent_pid=123,
            )

    def test_switch_reaches_the_runner_env(self) -> None:
        self.assertEqual(self._runner_env({RELAY_ONLY_ENV_VAR: "1"}).get(RELAY_ONLY_ENV_VAR), "1")

    def test_switch_crosses_the_host_daemon_and_runner_env(self) -> None:
        for server_url in (None, "https://service.example/api"):
            with (
                self.subTest(server_url=server_url),
                mock.patch.dict(os.environ, {RELAY_ONLY_ENV_VAR: "1"}),
                mock.patch("omnigent.onboarding.provider_config.load_config", dict),
            ):
                os.environ.pop(connect.RUNNER_ENV_PASSTHROUGH_ENV_VAR, None)
                daemon_env = cli._build_host_daemon_env(server_url=server_url)
                self.assertEqual(daemon_env.get(RELAY_ONLY_ENV_VAR), "1")
                self.assertEqual(self._runner_env(daemon_env).get(RELAY_ONLY_ENV_VAR), "1")


if __name__ == "__main__":
    unittest.main()
