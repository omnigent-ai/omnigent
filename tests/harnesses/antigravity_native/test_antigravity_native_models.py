"""Pre-launch agy model catalog: the ACP probe, the signed-in listing, and the cache."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.harnesses.antigravity_native import models
from omnigent.harnesses.antigravity_native.credentials import AntigravityCredentials
from omnigent.harnesses.antigravity_native.models import (
    AgyModelCatalogError,
    agy_model_options,
    probe_acp_model_catalog,
)

# A stand-in ``agy acp``: answers initialize/authenticate/session/new over stdio
# and records its argv, cwd, and key so the test can assert what the probe sent.
_FAKE_AGY = r"""
import json, os, sys
record, behavior = sys.argv[1], sys.argv[2]
args = sys.argv[3:]
with open(record, "w") as f:
    json.dump({"args": args, "cwd": os.getcwd(), "key": os.environ.get("GEMINI_API_KEY")}, f)
if behavior == "hang":
    sys.stdin.read()
for line in sys.stdin:
    msg = json.loads(line)
    method = msg["method"]
    note = {"jsonrpc": "2.0", "method": "session/update", "params": {}}
    sys.stdout.write(json.dumps(note) + "\n")
    if method == "session/new" and behavior == "auth-error":
        reply = {"error": {"code": -32000, "message": "Authentication required"}}
    elif method == "session/new":
        reply = {"result": {"sessionId": "s1", "models": {
            "currentModelId": "gemini-3.1-pro-low",
            "availableModels": [
                {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                {"modelId": "gemini-3.1-pro-low", "name": "Gemini 3.1 Pro (Low)"},
                {"modelId": "bare-id"},
                {"name": "no id"},
            ],
        }}}
    else:
        reply = {"result": {}}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], **reply}) + "\n")
    sys.stdout.flush()
"""


@pytest.fixture(autouse=True)
def fresh_cache() -> None:
    models.clear_agy_model_cache()


def _fake_agy(tmp_path: Path, behavior: str = "ok") -> tuple[list[str], Path]:
    script = tmp_path / "fake_agy.py"
    script.write_text(_FAKE_AGY)
    record = tmp_path / "record.json"
    return [sys.executable, str(script), str(record), behavior], record


def test_probe_reads_agys_catalog_in_a_throwaway_home(tmp_path: Path) -> None:
    command, record = _fake_agy(tmp_path)

    rows = probe_acp_model_catalog(command, "placeholder-key")

    assert rows == [
        {"id": "gemini-4-neon-high", "displayName": "Gemini 4 Neon (High)", "isDefault": False},
        # The scratch agy's currentModelId isn't the user's configured default.
        {"id": "gemini-3.1-pro-low", "displayName": "Gemini 3.1 Pro (Low)", "isDefault": False},
        {"id": "bare-id", "displayName": "bare-id", "isDefault": False},
    ]
    sent = json.loads(record.read_text())
    assert sent["key"] == "placeholder-key"
    # agy's state goes to a scratch --gemini_dir, never the user's ~/.gemini.
    assert sent["args"][0] == "--gemini_dir" and sent["args"][2] == "acp"
    gemini_dir = Path(sent["args"][1])
    assert gemini_dir.resolve().parent == Path(sent["cwd"]).resolve().parent
    assert not gemini_dir.parent.exists(), "scratch dir must be removed"


def test_probe_reports_an_rpc_error(tmp_path: Path) -> None:
    command, _record = _fake_agy(tmp_path, "auth-error")
    with pytest.raises(AgyModelCatalogError, match="Authentication required"):
        probe_acp_model_catalog(command, "placeholder-key")


def test_probe_times_out_on_a_silent_agent(tmp_path: Path) -> None:
    command, _record = _fake_agy(tmp_path, "hang")
    with pytest.raises(AgyModelCatalogError, match="timed out"):
        probe_acp_model_catalog(command, "placeholder-key", timeout_s=1.0)


def test_probe_reports_a_missing_binary(tmp_path: Path) -> None:
    with pytest.raises(AgyModelCatalogError, match="could not start"):
        probe_acp_model_catalog([str(tmp_path / "missing-agy")], "placeholder-key")


def test_options_probe_with_credentials_and_cache_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], str]] = []

    def fake_probe(command: list[str], api_key: str) -> list[dict[str, object]]:
        calls.append((command, api_key))
        return [{"id": "gemini-3.1-pro-low", "displayName": "Gemini", "isDefault": True}]

    monkeypatch.setattr(
        models,
        "resolve_antigravity_credentials",
        lambda: AntigravityCredentials("fake-key", "https://gemini.example"),
    )
    monkeypatch.setattr(models, "agy_binary_path", lambda: "/test/agy")
    monkeypatch.setattr(models, "probe_acp_model_catalog", fake_probe)

    first = agy_model_options()
    first[0]["id"] = "mutated"
    assert agy_model_options()[0]["id"] == "gemini-3.1-pro-low"
    assert calls == [(["/test/agy"], "fake-key")]


def test_options_wrap_credential_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise RuntimeError("The selected Gemini provider has no usable API key.")

    monkeypatch.setattr(models, "resolve_antigravity_credentials", broken)
    with pytest.raises(AgyModelCatalogError, match="no usable API key"):
        agy_model_options()


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        # Signed in, agy prints tab-separated id/name rows and marks no default.
        (
            0,
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\n",
            "Fetching available models...",
            [
                {
                    "id": "gemini-4-neon-high",
                    "displayName": "Gemini 4 Neon (High)",
                    "isDefault": False,
                },
                {
                    "id": "claude-opus-5-5-low",
                    "displayName": "Claude Opus 5.5 (Low)",
                    "isDefault": False,
                },
            ],
        ),
        # Signed out is an expected state: no rows, not a failed lookup.
        (1, "Fetching available models...\n", "Error: Please sign in to view models.", []),
    ],
)
def test_options_without_credentials_use_agys_own_listing(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str,
    stderr: str,
    expected: list[dict[str, object]],
) -> None:
    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv == ["/test/agy", "models"]
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(models, "resolve_antigravity_credentials", lambda: None)
    monkeypatch.setattr(models, "agy_binary_path", lambda: "/test/agy")
    monkeypatch.setattr(models.subprocess, "run", fake_run)

    assert agy_model_options() == expected


def test_listing_failure_other_than_sign_in_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 2, stdout="", stderr="boom")

    monkeypatch.setattr(models, "resolve_antigravity_credentials", lambda: None)
    monkeypatch.setattr(models, "agy_binary_path", lambda: "/test/agy")
    monkeypatch.setattr(models.subprocess, "run", fake_run)
    with pytest.raises(AgyModelCatalogError, match="status 2"):
        agy_model_options()
