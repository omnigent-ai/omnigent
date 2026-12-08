"""Guard tests for deploy_test_app.py: python3 -m unittest discover -s <this dir>."""

from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_test_app as deploy
import run_deploy
import watch_test_app as watch

BUNDLE = """\
bundle:
  # Pinned to the pre-rename name.
  name: omnigents

resources:
  apps:
    # Resource key kept as "omnigents".
    omnigents:
      name: ${var.app_name}

.prod_workspace: &prod_workspace
  root_path: /Workspace/Users/someone/.bundle/${bundle.name}/${var.app_name}

targets:
  prod:
    workspace: *prod_workspace
  prod-no-otel:
    workspace: *prod_workspace
"""


class TargetGuardTest(unittest.TestCase):
    def test_pinned_target_passes(self) -> None:
        deploy.check_target(deploy.PINNED)

    def test_other_targets_are_refused(self) -> None:
        refused = [
            replace(deploy.PINNED, app_name="omnigent-ticket-board"),
            replace(deploy.PINNED, app_name="omnigents"),
            replace(deploy.PINNED, app_name="daniel-omni-test-app-2"),
            replace(deploy.PINNED, app_name=" daniel-omni-test-app"),
            replace(deploy.PINNED, profile="DEFAULT"),
            replace(
                deploy.PINNED,
                lakebase_branch="projects/omnigent-ticket-board/branches/production",
            ),
            replace(
                deploy.PINNED,
                lakebase_database="projects/omnigents/branches/production/databases/x",
            ),
            replace(deploy.PINNED, volume_name="omnigents.ticket_board.artifacts"),
            replace(deploy.PINNED, volume_name="omnigents.default.omnigents"),
            replace(deploy.PINNED, dab_target="influencer"),
        ]
        for target in refused:
            with self.subTest(target=target), self.assertRaises(deploy.GuardError):
                deploy.check_target(target)

    def test_deploy_argv_is_rechecked(self) -> None:
        argv = deploy.build_deploy_argv("usage_page,workflows", "MEDIUM")
        deploy.check_deploy_argv(argv)
        swapped = [*argv]
        swapped[swapped.index("--app-name") + 1] = "omnigent-ticket-board"
        duplicated = [*argv, "--volume-name", "omnigents.ticket_board.artifacts"]
        volume_at = argv.index("--volume-name")
        missing_volume = argv[:volume_at] + argv[volume_at + 2 :]
        for bad in (swapped, duplicated, [*argv, "--app-name=omnigents"], missing_volume):
            with self.subTest(argv=bad), self.assertRaises(deploy.GuardError):
                deploy.check_deploy_argv(bad)

    def test_assertion_flags_must_match(self) -> None:
        args = deploy.parse_args(["verify", "--app-name", "omnigent-ticket-board"])
        with self.assertRaises(deploy.GuardError):
            deploy.command_verify(args)

    def test_foreign_app_resources_are_refused(self) -> None:
        deploy.check_expected_resources(deploy.expected_app_resources())
        foreign = [
            {
                "name": "postgres",
                "postgres": {
                    "branch": "projects/omnigent-ticket-board/branches/production",
                    "database": deploy.LAKEBASE_DATABASE,
                },
            }
        ]
        with self.assertRaises(deploy.GuardError):
            deploy.check_expected_resources(foreign)

    def test_app_url_must_be_in_pinned_workspace(self) -> None:
        good = {
            "name": deploy.APP_NAME,
            "url": f"https://{deploy.APP_NAME}-{deploy.WORKSPACE_ID}.example.com",
        }
        deploy.check_app_identity(good)
        with self.assertRaises(deploy.GuardError):
            deploy.check_app_identity({**good, "url": f"https://{deploy.APP_NAME}-1.example.com"})


class BundleGuardTest(unittest.TestCase):
    def test_per_app_bundle_passes(self) -> None:
        deploy.check_bundle_config(BUNDLE)

    def test_shared_state_path_is_refused(self) -> None:
        shared = BUNDLE.replace("/${bundle.name}/${var.app_name}", "/${bundle.name}")
        with self.assertRaises(deploy.GuardError):
            deploy.check_bundle_config(shared)

    def test_fixed_app_name_is_refused(self) -> None:
        with self.assertRaises(deploy.GuardError):
            deploy.check_bundle_config(BUNDLE.replace("${var.app_name}\n", "omnigents\n", 1))

    def test_state_app_names(self) -> None:
        terraform = {
            "resources": [
                {"type": "databricks_app", "instances": [{"attributes": {"name": "a"}}]},
                {"type": "databricks_job", "instances": [{"attributes": {"name": "j"}}]},
            ]
        }
        direct = {"state": {"resources.apps.omnigents": {"__id__": "c", "state": {"name": "b"}}}}
        self.assertEqual(deploy.app_names_in_state(terraform), {"a"})
        self.assertEqual(deploy.app_names_in_state(direct), {"b", "c"})

    def test_wheel_ignores_are_stripped(self) -> None:
        text = "dist/\ndeploy/databricks/**/*.whl\n*.whl\nnode_modules/\n"
        self.assertEqual(deploy.strip_wheel_ignores(text), "dist/\nnode_modules/\n")


class LockPinTest(unittest.TestCase):
    MIRROR = "https://mirror.example.com"

    def test_mirror_urls_become_pypi_urls(self) -> None:
        lock = (
            f'source = {{ registry = "{self.MIRROR}/simple/" }}\n'
            f'sdist = {{ url = "{self.MIRROR}/packages/ab/cd/a-1.tar.gz", hash = "sha256:0" }}\n'
            'source = { path = "omnigent-1-py3-none-any.whl" }\n'
        )
        pinned = run_deploy.pin_lock_to_pypi(lock)
        self.assertIn(f'registry = "{run_deploy.PYPI_SIMPLE}"', pinned)
        self.assertIn(f'url = "{run_deploy.PYPI_FILES}ab/cd/a-1.tar.gz"', pinned)
        self.assertIn('path = "omnigent-1-py3-none-any.whl"', pinned)
        self.assertEqual(run_deploy.pin_lock_to_pypi(pinned), pinned)

    def test_unknown_file_urls_are_refused(self) -> None:
        lock = 'wheels = [{ url = "https://other.example.com/a-1-py3-none-any.whl" }]\n'
        with self.assertRaises(SystemExit):
            run_deploy.pin_lock_to_pypi(lock)


class WatchGuardTest(unittest.TestCase):
    def test_host_environment_drops_session_and_host_scope(self) -> None:
        inherited = {
            "HOME": "/home/someone",
            "PATH": "/tmp/session/clipboard-bin:/repo/.venv/bin:/usr/bin:/usr/bin",
            "OMNIGENT_RUNNER_ID": "runner_regular",
            "OMNIGENT_HARNESS_TMP_PARENT": "/tmp/x",
            "OMNIGENT_WRAPPER_COMMAND": "wrapper omni",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "abc",
            "VIRTUAL_ENV": "/repo/.venv",
            "DATABRICKS_CONFIG_PROFILE": "other",
            "BUNDLE_VAR_app_name": "other",
        }
        env = watch.host_env(inherited)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["OMNIGENT_WRAPPER_BYPASS"], "1")
        self.assertEqual(env["OMNIGENT_WRAPPER_COMMAND"], "wrapper omni")
        self.assertEqual(env["HOME"], "/home/someone")
        for dropped in (
            "OMNIGENT_RUNNER_ID",
            "OMNIGENT_HARNESS_TMP_PARENT",
            "CLAUDECODE",
            "CLAUDE_CODE_SESSION_ID",
            "VIRTUAL_ENV",
            "DATABRICKS_CONFIG_PROFILE",
            "BUNDLE_VAR_app_name",
        ):
            self.assertNotIn(dropped, env)

    def test_only_the_watch_session_and_worktree_are_used(self) -> None:
        watch.check_tmux_session(watch.TMUX_SESSION)
        for other in ("omni", "omni-app", "omni-app-2", "something-else"):
            with self.subTest(session=other), self.assertRaises(deploy.GuardError):
                watch.check_tmux_session(other)
        with self.assertRaises(deploy.GuardError):
            watch.check_watch_worktree(Path("/tmp/not-the-host-worktree"))

    def test_failed_or_hung_fetch_is_logged_and_skipped(self) -> None:
        import subprocess
        from unittest import mock

        logged: list[str] = []
        failed = subprocess.CompletedProcess([], 1, "", "Rate limit reached for ls-remote")
        hung = subprocess.TimeoutExpired(["git", "fetch"], watch.FETCH_TIMEOUT_SECONDS)
        with mock.patch.object(watch, "log", logged.append):
            with mock.patch.object(watch, "git", return_value=failed):
                self.assertIsNone(watch.fetch_tip(Path("/tmp")))
            with mock.patch.object(watch, "git", side_effect=hung):
                self.assertIsNone(watch.fetch_tip(Path("/tmp")))
        self.assertIn("Rate limit", logged[0])
        self.assertIn("timed out", logged[1])

    def test_no_new_tip_leaves_the_host_alone(self) -> None:
        from unittest import mock

        host = mock.Mock()
        state = {"synced": "a" * 40}
        for tip in (None, "a" * 40):
            with mock.patch.object(watch, "fetch_tip", return_value=tip):
                watch.poll_and_sync(host, Path("/tmp"), state, 60)
        host.stop.assert_not_called()
        host.start.assert_not_called()

    def test_script_digest_tracks_scripts_but_not_tests(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            (directory / "watch_test_app.py").write_text("one")
            first = watch.script_digest(directory)
            (directory / "test_watch.py").write_text("ignored")
            self.assertEqual(watch.script_digest(directory), first)
            (directory / "watch_test_app.py").write_text("two")
            self.assertNotEqual(watch.script_digest(directory), first)


if __name__ == "__main__":
    unittest.main()
