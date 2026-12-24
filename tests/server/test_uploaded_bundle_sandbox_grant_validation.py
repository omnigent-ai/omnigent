"""Tests for containment of os_env.sandbox path grants on uploaded agent bundles."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.bwrap_sandbox import _resolve_grant
from omnigent.inner.sandbox import resolve_sandbox
from omnigent.server.agent_config import edit_agent_bundle
from omnigent.server.bundles import (
    CredentialProxyNotAllowedError,
    credential_proxies_unchanged,
    validate_agent_bundle,
)
from omnigent.server.routes.session_mcp_servers import (
    _delete_mcp_server,
    _find_mcp_location,
    _replace_mcp_server,
    _tar_gz_dir,
)
from omnigent.server.schemas import AgentConfigPatch, UpsertMCPServerRequest
from omnigent.spec import extract_safe, load
from tests._helpers.session import bundle_files

_LOCATIONS = ("root", "terminal", "grandchild", "grandchild_terminal")
_GRANT_FIELDS = ("read_paths", "write_paths", "write_files")
_BAD_GRANTS = (
    "/etc",
    "/root/.ssh",
    "/root/.ssh/authorized_keys",
    "../outside",
    "~",
    "~/.ssh",
    r"C:\Windows",
    r"\\server\share",
    r"..\outside",
)
_VALID_GRANTS = (".", "subdir", "nested/subdir")


def _config(name: str) -> dict[str, object]:
    return {
        "spec_version": 1,
        "name": name,
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        "prompt": "hello",
    }


def _os_env(field: str, grant: object) -> dict[str, object]:
    return {
        "type": "caller_process",
        "cwd": ".",
        "sandbox": {"type": "none", field: [grant]},
    }


def _set_grant(config: dict[str, object], field: str, grant: object, *, terminal: bool) -> None:
    if terminal:
        config["terminals"] = {"shell": {"command": "sh", "os_env": _os_env(field, grant)}}
    else:
        config["os_env"] = _os_env(field, grant)


def _bundle(location: str, field: str, grant: object) -> bytes:
    root = _config("root")
    files = {"config.yaml": root}

    if location in ("root", "terminal"):
        _set_grant(root, field, grant, terminal=location == "terminal")
    else:
        child = _config("child")
        grandchild = _config("grandchild")
        root["tools"] = {"agents": ["child"]}
        child["tools"] = {"agents": ["grandchild"]}
        _set_grant(grandchild, field, grant, terminal=location == "grandchild_terminal")
        files["agents/child/config.yaml"] = child
        files["agents/child/agents/grandchild/config.yaml"] = grandchild

    return bundle_files({path: json.dumps(config).encode() for path, config in files.items()})


class UploadedBundleSandboxGrantValidationTest(unittest.TestCase):
    def test_rejects_escaping_grant(self) -> None:
        for location in _LOCATIONS:
            for field in _GRANT_FIELDS:
                for bad in _BAD_GRANTS:
                    with self.subTest(location=location, field=field, grant=bad):
                        with self.assertRaisesRegex(
                            OmnigentError,
                            r"os_env\.sandbox\." + field + r" entries must be relative paths",
                        ) as raised:
                            validate_agent_bundle(_bundle(location, field, bad))
                        self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)

    def test_accepts_contained_grant(self) -> None:
        for location in _LOCATIONS:
            for field in _GRANT_FIELDS:
                for good in _VALID_GRANTS:
                    with self.subTest(location=location, field=field, grant=good):
                        spec = validate_agent_bundle(_bundle(location, field, good))
                        self.assertEqual(spec.name, "root")

    def test_rejects_structured_write_path_grant(self) -> None:
        # write_paths also accepts the {path, copy_on_write} mapping form; the
        # path inside it must be validated like the string shorthand.
        for bad in ("/root/.ssh", "~/.ssh", "../outside"):
            with self.subTest(grant=bad):
                with self.assertRaisesRegex(
                    OmnigentError,
                    r"os_env\.sandbox\.write_paths entries must be relative paths",
                ):
                    validate_agent_bundle(_bundle("root", "write_paths", {"path": bad}))

    def test_direct_trusted_caller_allows_absolute_grant(self) -> None:
        for field in _GRANT_FIELDS:
            with self.subTest(field=field):
                spec = validate_agent_bundle(
                    _bundle("root", field, "/operator/workspace"),
                    enforce_handler_allowlist=False,
                )
                self.assertEqual(spec.name, "root")

    def test_relative_grant_cannot_follow_workspace_symlink_after_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            workspace = Path(tempdir) / "workspace"
            outside = Path(tempdir) / "outside"
            workspace.mkdir()
            outside.mkdir()

            for field in _GRANT_FIELDS:
                with self.subTest(field=field):
                    spec = validate_agent_bundle(_bundle("root", field, "linked/file"))
                    assert spec.os_env is not None
                    (workspace / "linked").symlink_to(outside, target_is_directory=True)
                    with patch.dict(os.environ, {"OMNIGENT_RUNNER_WORKSPACE": str(workspace)}):
                        with self.assertRaisesRegex(ValueError, "outside its working directory"):
                            resolve_sandbox(spec.os_env, workspace)
                        with self.assertRaisesRegex(ValueError, "outside its working directory"):
                            _resolve_grant(workspace, "linked/file")
                    (workspace / "linked").unlink()

    def test_contained_symlink_and_trusted_absolute_grant_remain_usable(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            workspace = Path(tempdir) / "workspace"
            target = workspace / "target"
            outside = Path(tempdir) / "outside"
            target.mkdir(parents=True)
            outside.mkdir()
            (workspace / "linked").symlink_to(target, target_is_directory=True)
            with patch.dict(os.environ, {"OMNIGENT_RUNNER_WORKSPACE": str(workspace)}):
                spec = validate_agent_bundle(_bundle("root", "read_paths", "linked/file"))
                assert spec.os_env is not None
                policy = resolve_sandbox(spec.os_env, workspace)
                self.assertEqual(policy.read_roots, [target / "file"])

                trusted = validate_agent_bundle(
                    _bundle("root", "read_paths", str(outside)),
                    enforce_handler_allowlist=False,
                )
                assert trusted.os_env is not None
                self.assertEqual(resolve_sandbox(trusted.os_env, workspace).read_roots, [outside])


_PROXY_LOCATIONS = (
    "root",
    "terminal",
    "child",
    "grandchild_terminal",
    "pruned_child",
    "pruned_child_terminal",
)


def _proxy_os_env() -> dict[str, object]:
    return {
        "type": "caller_process",
        "sandbox": {
            "type": "linux_bwrap",
            "egress_rules": ["GET example.test/**"],
            "credential_proxy": [
                {
                    "type": "https_bearer",
                    "target": "example.test",
                    "source": {"env": "TEST_CREDENTIAL"},
                }
            ],
        },
    }


def _proxy_bundle(location: str) -> bytes:
    """Build a bundle whose only credential proxy sits at *location*.

    ``pruned_*`` locations put the proxy under a child naming a harness this build
    does not know: the compatibility load drops that child, but the authored bytes
    still carry it.
    """
    root = _config("root")
    files: dict[str, dict[str, object]] = {}
    if location == "root":
        root["os_env"] = _proxy_os_env()
    elif location == "terminal":
        root["terminals"] = {"shell": {"command": "sh", "os_env": _proxy_os_env()}}
    else:
        harness = "unsupported-harness" if location.startswith("pruned") else "claude-sdk"
        child = _config("child")
        child["executor"] = {"type": "omnigent", "config": {"harness": harness}}
        root["tools"] = {"agents": ["child"]}
        if location in ("child", "pruned_child"):
            child["os_env"] = _proxy_os_env()
        else:
            child["terminals"] = {"shell": {"command": "sh", "os_env": _proxy_os_env()}}
        files["agents/child/config.yaml"] = child
    files["config.yaml"] = root
    return _archive(files)


def _plain_bundle() -> bytes:
    child = _config("child")
    root = _config("root")
    root["tools"] = {"agents": ["child"]}
    return _archive({"config.yaml": root, "agents/child/config.yaml": child})


def _archive(files: dict[str, dict[str, object]]) -> bytes:
    return bundle_files({path: json.dumps(config).encode() for path, config in files.items()})


class UploadedCredentialProxyValidationTest(unittest.TestCase):
    def test_upload_refuses_credential_proxy_at_every_node(self) -> None:
        for location in _PROXY_LOCATIONS:
            with self.subTest(location=location):
                with self.assertRaisesRegex(
                    OmnigentError, r"may not configure a credential proxy"
                ) as raised:
                    validate_agent_bundle(_proxy_bundle(location))
                self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)

    def test_operator_and_server_loads_keep_credential_proxy(self) -> None:
        for location in _PROXY_LOCATIONS:
            with self.subTest(location=location):
                with tempfile.TemporaryDirectory() as tempdir:
                    spec = load(
                        _proxy_bundle(location),
                        dest=Path(tempdir) / "agent",
                        expand_env=False,
                        enforce_handler_allowlist=False,
                        prune_invalid_sub_agents=True,
                    )
                self.assertEqual(spec.name, "root")
                if not location.startswith("pruned"):
                    self.assertEqual(
                        validate_agent_bundle(
                            _proxy_bundle(location), enforce_handler_allowlist=False
                        ).name,
                        "root",
                    )

    def test_upload_without_credential_proxy_is_accepted(self) -> None:
        self.assertEqual(validate_agent_bundle(_plain_bundle()).name, "root")

    def test_stored_proxy_bundle_stays_readable_and_editable(self) -> None:
        # A stored bundle may predate the upload refusal: its config page and edits
        # keep working while its credential proxy is carried over unchanged.
        for location in ("root", "terminal", "child"):
            with self.subTest(location=location):
                stored = _proxy_bundle(location)
                _, spec = edit_agent_bundle(stored, None)
                self.assertEqual(spec.name, "root")
                edited, spec = edit_agent_bundle(stored, AgentConfigPatch(description="new"))
                self.assertEqual(spec.description, "new")
                self.assertTrue(credential_proxies_unchanged(stored, edited))

    def test_inline_mcp_edits_keep_a_proxy_under_a_yaml_boolean_terminal_name(self) -> None:
        # The spec parser reads an unquoted ``on`` key as a string; a rewrite that read it
        # as a boolean would rename the terminal and count its proxy as moved.
        for terminal in ("on", "off", "yes", "no"):
            for action in ("update", "delete"):
                with self.subTest(terminal=terminal, action=action):
                    proxy = json.dumps(_proxy_os_env())
                    stored = bundle_files(
                        {
                            "config.yaml": (
                                "spec_version: 1\n"
                                "name: root\n"
                                "executor: {type: omnigent, config: {harness: claude-sdk}}\n"
                                "prompt: hello\n"
                                "terminals:\n"
                                f"  {terminal}: {{command: sh, os_env: {proxy}}}\n"
                                "tools:\n"
                                "  docs: {type: mcp, url: 'https://example.test/mcp'}\n"
                            ).encode()
                        }
                    )
                    with tempfile.TemporaryDirectory() as tempdir:
                        root = Path(tempdir) / "agent"
                        extract_safe(stored, root)
                        location = _find_mcp_location(root, "docs")
                        self.assertIsNotNone(location)
                        assert location is not None
                        if action == "update":
                            body = UpsertMCPServerRequest(
                                name="docs", transport="http", url="https://example.test/v2"
                            )
                            _replace_mcp_server(location, "docs", body)
                        else:
                            _delete_mcp_server(location, "docs")
                        edited = _tar_gz_dir(root, original_bundle=stored)
                    self.assertTrue(credential_proxies_unchanged(stored, edited))
                    spec = validate_agent_bundle(edited, allow_credential_proxy=True)
                    self.assertEqual(list(spec.terminals or {}), [terminal])

    def test_an_edit_may_not_add_or_change_a_credential_proxy(self) -> None:
        plain = _plain_bundle()
        self.assertTrue(credential_proxies_unchanged(plain, plain))
        self.assertFalse(credential_proxies_unchanged(plain, _proxy_bundle("root")))
        self.assertFalse(
            credential_proxies_unchanged(_proxy_bundle("root"), _proxy_bundle("child"))
        )
        with self.assertRaises(CredentialProxyNotAllowedError) as raised:
            validate_agent_bundle(_proxy_bundle("root"))
        self.assertEqual(raised.exception.code, ErrorCode.INVALID_INPUT)


if __name__ == "__main__":
    unittest.main()
