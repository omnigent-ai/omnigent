"""Which Genie permission modes the host's Genie admin policy forbids, for the New Chat picker.

The picker greys out what :func:`genie_forbidden_permission_modes` returns; the runtime narrows
the same modes (:func:`_within_admin_policy`), so the two must agree. The probe asks a real
``genie app-server`` process; here a fake one speaks its JSON-RPC lines.
"""

from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

from omnigent.inner.genie_executor import (
    _GENIE_THREAD_START_SETTINGS,
    _within_admin_policy,
    genie_forbidden_permission_modes,
    probe_genie_forbidden_permission_modes,
)

# Genie's admin policy (requirements.toml) as the executor reads it, per thread/start key.
_FORCES_APPROVAL = {
    "approvalPolicy": frozenset({"on-request", "untrusted"}),
    "sandbox": frozenset({"read-only", "workspace-write"}),
}
_KEEPS_THE_SANDBOX = {
    "approvalPolicy": frozenset({"on-request", "untrusted", "never"}),
    "sandbox": frozenset({"read-only", "workspace-write"}),
}
_USER_REVIEWS_ONLY = {"approvalsReviewer": frozenset({"user"})}
_READ_ONLY = {"sandbox": frozenset({"read-only"})}
_POLICIES = [{}, _FORCES_APPROVAL, _KEEPS_THE_SANDBOX, _USER_REVIEWS_ONLY, _READ_ONLY]


class TestForbiddenModes:
    def test_no_policy_forbids_nothing(self) -> None:
        assert genie_forbidden_permission_modes({}) == {}

    @pytest.mark.parametrize("policy", [_FORCES_APPROVAL, _KEEPS_THE_SANDBOX])
    def test_a_policy_that_keeps_the_sandbox_forbids_full_access(
        self, policy: dict[str, frozenset[str]]
    ) -> None:
        forbidden = genie_forbidden_permission_modes(policy)
        assert set(forbidden) == {"full-access"}
        assert "full access" in forbidden["full-access"]

    def test_a_policy_without_the_reviewer_forbids_approve_for_me(self) -> None:
        forbidden = genie_forbidden_permission_modes(_USER_REVIEWS_ONLY)
        assert set(forbidden) == {"approve-for-me"}
        assert "reviewer" in forbidden["approve-for-me"]

    def test_a_read_only_policy_forbids_every_mode(self) -> None:
        assert set(genie_forbidden_permission_modes(_READ_ONLY)) == set(
            _GENIE_THREAD_START_SETTINGS
        )

    @pytest.mark.parametrize("policy", _POLICIES)
    def test_the_picker_forbids_exactly_the_modes_the_runtime_would_change(
        self, policy: dict[str, frozenset[str]]
    ) -> None:
        changed = {
            mode
            for mode, settings in _GENIE_THREAD_START_SETTINGS.items()
            if _within_admin_policy(settings, policy) != settings
        }
        assert set(genie_forbidden_permission_modes(policy)) == changed


# A stand-in for ``genie app-server``: JSON-RPC lines on stdin/stdout. FAKE_GENIE sets what it
# does; it records its GENIE_HOME, and whether config.toml was there, to FAKE_GENIE_RECORD.
_FAKE_GENIE = textwrap.dedent(
    """\
    import json, os, sys, time
    behaviour = os.environ.get("FAKE_GENIE", "ok")
    home = os.environ.get("GENIE_HOME", "")
    with open(os.environ["FAKE_GENIE_RECORD"], "w") as record:
        json.dump({"argv": sys.argv[1:], "home": home,
                   "config": os.path.isfile(os.path.join(home, "config.toml"))}, record)
    if behaviour == "exit":
        sys.exit(3)
    def send(message):
        sys.stdout.write(json.dumps(message) + "\\n")
        sys.stdout.flush()
    initialized = experimental = False
    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        if method == "initialize":
            experimental = message["params"]["capabilities"].get("experimentalApi") is True
            send({"method": "configWarning", "params": {"summary": "noise"}})
            send({"id": message["id"], "result": {"userAgent": "genie/0.6.0"}})
        elif method == "initialized":
            initialized = True
        elif method == "configRequirements/read":
            if behaviour == "hang":
                time.sleep(3600)
            if behaviour == "error":
                send({"id": message["id"], "error": {"code": -32601, "message": "no such method"}})
                continue
            if not initialized:
                send({"id": message["id"], "error": {"code": -32600, "message": "uninitialized"}})
                continue
            requirements = json.loads(os.environ["FAKE_REQUIREMENTS"])
            if requirements and not experimental:
                # Like Genie: experimental fields only reach a client that asked for them.
                requirements.pop("allowedApprovalPolicies", None)
                requirements.pop("allowedApprovalsReviewers", None)
            send({"id": message["id"], "result": {"requirements": requirements}})
    """
)


@pytest.fixture
def fake_genie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the probe at the fake app-server; returns where it records its launch."""
    script = tmp_path / "fake_genie.py"
    script.write_text(_FAKE_GENIE)
    binary = tmp_path / "genie"
    binary.write_text(f'#!/bin/sh\nexec {sys.executable} -I {script} "$@"\n')
    binary.chmod(0o755)
    user_home = tmp_path / "user-genie-home"
    user_home.mkdir()
    (user_home / "config.toml").write_text('model_provider = "databricks"\n')
    record = tmp_path / "record.json"
    monkeypatch.setenv("OMNIGENT_GENIE_PATH", str(binary))
    monkeypatch.setenv("GENIE_HOME", str(user_home))
    monkeypatch.setenv("FAKE_GENIE_RECORD", str(record))
    monkeypatch.setenv(
        "FAKE_REQUIREMENTS",
        json.dumps(
            {
                "allowedApprovalPolicies": ["on-request", "untrusted"],
                "allowedSandboxModes": ["read-only", "workspace-write"],
            }
        ),
    )
    return record


class TestProbe:
    async def test_a_policy_that_forces_approval_forbids_full_access(
        self, fake_genie: Path
    ) -> None:
        forbidden = await probe_genie_forbidden_permission_modes()
        assert forbidden is not None
        assert set(forbidden) == {"full-access"}
        assert json.loads(fake_genie.read_text())["argv"] == ["app-server"]

    async def test_the_probe_reads_genie_s_experimental_policy_fields(
        self, fake_genie: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "FAKE_REQUIREMENTS", json.dumps({"allowedApprovalsReviewers": ["user"]})
        )
        assert set(await probe_genie_forbidden_permission_modes() or {}) == {"approve-for-me"}

    async def test_no_policy_forbids_nothing(
        self, fake_genie: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FAKE_REQUIREMENTS", "null")
        assert await probe_genie_forbidden_permission_modes() == {}

    async def test_the_probe_runs_in_a_private_seeded_home_it_removes(
        self, fake_genie: Path
    ) -> None:
        await probe_genie_forbidden_permission_modes()
        record = json.loads(fake_genie.read_text())
        assert record["home"] and record["home"] != os.environ["GENIE_HOME"]
        # Seeded with the user's config.toml, which names the provider whose policy applies.
        assert record["config"] is True
        assert not Path(record["home"]).exists()

    @pytest.mark.parametrize("behaviour", ["error", "exit"])
    async def test_a_failed_read_is_unknown(
        self, fake_genie: Path, monkeypatch: pytest.MonkeyPatch, behaviour: str
    ) -> None:
        monkeypatch.setenv("FAKE_GENIE", behaviour)
        assert await probe_genie_forbidden_permission_modes() is None

    async def test_a_hung_read_is_unknown(
        self, fake_genie: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FAKE_GENIE", "hang")
        assert await probe_genie_forbidden_permission_modes(timeout_s=1.0) is None

    async def test_no_genie_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("omnigent.inner.genie_executor._find_genie_cli", lambda: None)
        assert await probe_genie_forbidden_permission_modes() is None
