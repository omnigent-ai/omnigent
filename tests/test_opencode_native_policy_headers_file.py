"""Guard tests for the opencode-native policy fallback headers file.

The opencode-native policy plugin's fallback request headers carry the runner's
bearer. They are written to a 0600 file in the bridge directory, never put in
the environment ``opencode serve`` and the agent's shell inherit.
"""

from __future__ import annotations

import inspect
import json
import stat
import tempfile
import unittest
from pathlib import Path

from omnigent.harnesses.opencode_native import bridge as opencode_bridge
from omnigent.runner.native import orchestration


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
            'if _policy_headers:\n            policy_env["OMNIGENT_POLICY_HEADERS_FILE"]', source
        )


if __name__ == "__main__":
    unittest.main()
