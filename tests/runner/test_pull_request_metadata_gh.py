"""Marked pull request calls through the real ``gh`` runner, with a fake ``gh`` on PATH.

Here the process, its environment and its timeout are real; only the ``gh`` executable is a
stand-in that answers as a signed-in host would. No call reaches GitHub.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner.session_prs import PullRequestRef

PR = "https://github.com/example-org/example-repo/pull/7"
TOKEN = "gho_example_fake_gh_active_token"

_FAKE_GH = """\
import hashlib, json, os, sys, time

args = sys.argv[1:]
token = os.environ.get("GH_TOKEN") or os.environ.get("GH_ENTERPRISE_TOKEN")
active = os.environ.get("FAKE_GH_ACTIVE_TOKEN", "")
if args[:2] == ["auth", "token"]:
    if not active:
        sys.stderr.write("no oauth token found\\n")
        sys.exit(1)
    print(active)
    sys.exit(0)
if args[:2] == ["api", "--hostname"] and args[3:4] == ["user"]:
    mode = os.environ.get("FAKE_GH_USER", "ok")
    if mode == "sleep":
        time.sleep(30)
    if mode == "401" or token != active:
        sys.stderr.write("gh: Bad credentials (HTTP 401) for %s\\n" % token)
        sys.exit(1)
    print("active-user")
    sys.exit(0)
if args[:2] == ["api", "probe"]:
    digest = hashlib.sha256(str(token).encode()).hexdigest()
    print(json.dumps({"token_digest": digest}))
    sys.stderr.write("gh: notice: rate limit 4999/5000\\n")
    sys.exit(0)
sys.stderr.write("unexpected %r\\n" % args)
sys.exit(2)
"""


@pytest.fixture(autouse=True)
def fake_gh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(f"#!{sys.executable}\n{_FAKE_GH}", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    for name in ("GH_HOST", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FAKE_GH_ACTIVE_TOKEN", TOKEN)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: None)
    metadata.reset_for_tests()
    metadata.set_host_id("host-1")
    yield
    metadata.reset_for_tests()
    metadata.set_host_id(None)


def _probe(root: str) -> dict[str, Any]:
    """A read as the PR's reads run, passing gh's own error text on."""
    token = github._pr_token(root, PullRequestRef.from_url(PR))
    rc, out, err = github._gh(["api", "probe"], cwd=root, token=token)
    assert rc == 0, err
    return {**json.loads(out), "stderr": err}


def _ask(root: str) -> dict[str, Any]:
    request = SimpleNamespace(pull_request_metadata_sdk=True, pr_url=PR)
    return metadata.run_marked("GetPullRequest", root, request, lambda: _probe(root))


def _digest(token: str | None) -> str:
    return hashlib.sha256(str(token).encode()).hexdigest()


def test_a_marked_read_runs_gh_with_the_active_token_and_names_its_login(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    answer = _ask(str(tmp_path))

    stamp = answer.pop(metadata.STAMP_KEY)
    assert answer == {
        "token_digest": _digest(TOKEN),
        "stderr": "gh: notice: rate limit 4999/5000\n",
    }
    assert (stamp["login"], stamp["account"]) == ("active-user", "active")
    assert TOKEN not in json.dumps(stamp) + caplog.text


@pytest.mark.parametrize("mode", ["401", "sleep"])
def test_a_login_gh_wont_name_reads_as_today(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """A 401 or a timed-out ``GET /user`` leaves the read as an unmarked one would run."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("FAKE_GH_USER", mode)
    monkeypatch.setattr(metadata, "_RESOLVE_SECONDS", 1.0)

    answer = _ask(str(tmp_path))

    stamp = answer.pop(metadata.STAMP_KEY)
    assert answer == {
        "token_digest": _digest(None),
        "stderr": "gh: notice: rate limit 4999/5000\n",
    }
    assert "login" not in stamp
    assert stamp["login_unresolved"] == "login_unknown"
    assert TOKEN not in json.dumps(stamp) + caplog.text
