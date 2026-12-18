"""A git provider defined outside omnigent drives the pull request panel and observer end to end.

The fake ``gitlab`` descriptor is registered at run time and its facet module is
injected into ``sys.modules``, so nothing in omnigent names it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import types
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from typing import Any, Literal
from urllib.parse import urlsplit

import pytest

import omnigent.git_providers as provider_registry
from omnigent.git_providers import (
    FacetModules,
    Instances,
    ParsedPullRequest,
    ParsedRemote,
    host_of,
    reset_for_tests,
)
from omnigent.runner import pr_resource
from omnigent.runner.git_providers import (
    FILE_DIFF_OBJECT,
    INFO_OBJECT,
    PR_DIFF_OBJECT,
    ProviderCapabilities,
    PullRequestAuth,
    PullRequestStatus,
    ShellPrOp,
    ShellSegment,
)
from omnigent.runner.git_providers.tool_output import pr_reference, result_objects
from omnigent.runner.pr_observer import extract_prs
from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry
from tests.budgets import budget
from tests.runner.git_provider_fixtures import register_provider

HOST = "git.example.test"
ORIGIN = f"https://{HOST}/g/s/p.git"
MR = f"https://{HOST}/g/s/p/-/merge_requests/7"
OTHER_MR = f"https://{HOST}/g/s/p/-/merge_requests/8"
INACCESSIBLE_MR = f"https://{HOST}/g/s/p/-/merge_requests/9"
_FACET_MODULE = "tests_git_providers_fake_gitlab_facet"
# The shell commands the fake recognizes: one write and one read.
_GLAB_CREATE = ("glab", "mr", "create")
_GLAB_VIEW = ("glab", "mr", "view")
_MCP_CREATE = "mcp__gitlab__create_merge_request"


class FakeGitLab:
    """Claims ``git.example.test`` and parses its merge request URLs."""

    id = "gitlab"
    display_name = "GitLab"
    request_name = "merge request"
    number_prefix = "!"
    default_hosts = (HOST,)
    facets = FacetModules(pull_requests=_FACET_MODULE)

    def matches_host(self, host: str, instances: Instances) -> bool:
        return host == HOST

    def parse_remote_url(self, url: str, instances: Instances) -> ParsedRemote | None:
        if host_of(url) != HOST:
            return None
        return ParsedRemote(self.id, HOST, urlsplit(url).path.strip("/").removesuffix(".git"))

    def parse_pr_url(self, url: str, instances: Instances) -> ParsedPullRequest | None:
        pattern = rf"https://{re.escape(HOST)}/(.+)/-/merge_requests/([1-9][0-9]*)"
        match = re.fullmatch(pattern, url.strip())
        if match is None:
            return None
        return ParsedPullRequest(self.id, HOST, match[1], int(match[2]), match[0])


class FakeGitLabFacet:
    """Records its calls; offers neither account nor base remote choices."""

    capabilities = ProviderCapabilities(
        account_switching=False,
        base_remote_selection=False,
        line_counts=False,
        linked_pr_diff=False,
    )

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.branch_pr: str | None = None

    def _info(self, **fields: Any) -> dict[str, Any]:
        auth: PullRequestAuth = {
            "authenticated": True,
            "hint": "Run glab auth login on the host.",
            "cli": None,
            "accounts": None,
            "selected_account": None,
        }
        return {
            "object": INFO_OBJECT,
            "available": True,
            "provider": "gitlab",
            "auth": auth,
            "capabilities": self.capabilities.to_json(),
            "branch": "feature",
            "base_ref": "main",
            "repo": {"name_with_owner": "g/s/p"},
            **fields,
        }

    def workspace_info(self, root: str) -> dict[str, Any]:
        self.calls.append("workspace_info")
        pr = {"url": self.branch_pr, "title": "Branch MR"} if self.branch_pr else None
        return self._info(pr=pr)

    def reference_info(self, root: str, reference: PullRequestRef) -> dict[str, Any]:
        self.calls.append("reference_info")
        pr = {
            "number": reference.number,
            "url": reference.url,
            "title": f" MR {reference.number} ",
        }
        return self._info(selected_pr_url=reference.url, pr=pr)

    def titles_available(self, root: str) -> bool:
        return True

    def pr_title(
        self, root: str, reference: PullRequestRef, deadline: float
    ) -> tuple[str | None, bool]:
        self.calls.append(f"pr_title:{reference.number}")
        return f"MR {reference.number}", False

    def verify_accessible(self, root: str, reference: PullRequestRef) -> None:
        self.calls.append("verify_accessible")
        if reference.number == 9:
            raise ValueError("Cannot read this merge request with glab on the host")

    def on_inferred_pr(self, root: str, reference: PullRequestRef) -> None:
        self.calls.append("on_inferred_pr")

    def changed_files(self, root: str, reference: PullRequestRef | None) -> dict[str, Any]:
        self.calls.append("changed_files")
        return {"object": "list", "data": [], "has_more": False}

    def pr_diff(self, root: str, reference: PullRequestRef | None) -> dict[str, Any]:
        self.calls.append("pr_diff")
        return {
            "object": PR_DIFF_OBJECT,
            "patch": "",
            "unavailable_reason": "pr_outside_workspace",
        }

    def file_diff(
        self,
        root: str,
        reference: PullRequestRef | None,
        path: str,
        *,
        base: str,
        previous_path: str | None,
        head_sha: str | None,
        base_sha: str | None,
    ) -> dict[str, Any]:
        self.calls.append("file_diff")
        return {"object": FILE_DIFF_OBJECT, "path": path, "before": None, "after": "new"}

    def set_preference(
        self,
        root: str,
        reference: PullRequestRef | None,
        *,
        account: str | None,
        remote: str | None,
    ) -> None:
        self.calls.append("set_preference")

    def shell_pr_operations(self, segments: Sequence[ShellSegment]) -> list[ShellPrOp]:
        ops = []
        for segment in segments:
            command = segment.invocation_tokens[:3]
            if command in {_GLAB_CREATE, _GLAB_VIEW}:
                creates = command == _GLAB_CREATE
                ops.append(
                    ShellPrOp(tracks=creates, creates=creates, target=None, content_only=False)
                )
        return ops

    def pr_from_object(self, obj: Mapping[str, object]) -> PullRequestRef | None:
        # glab prints a merge request's URL as ``web_url``, not a generic URL field.
        return pr_reference(obj.get("web_url"))

    def mcp_prs(
        self, tool_name: str, arguments: dict[str, object], result: object
    ) -> tuple[list[PullRequestRef], bool] | None:
        if tool_name != _MCP_CREATE:
            return None
        return [ref for obj in result_objects(result) if (ref := self.pr_from_object(obj))], True


@pytest.fixture
def facet(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeGitLabFacet]:
    """Register the fake provider and its facet module; forget both afterwards."""
    monkeypatch.setattr(provider_registry, "PROVIDER_MODULES", ("omnigent.git_providers.github",))
    monkeypatch.setattr(provider_registry.importlib.metadata, "entry_points", lambda **_: ())
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    fake = FakeGitLabFacet()
    module = types.ModuleType(_FACET_MODULE)
    module.PULL_REQUESTS = fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, _FACET_MODULE, module)
    reset_for_tests()
    register_provider(FakeGitLab())
    yield fake
    with pr_resource._DISCOVERY_LOCK:
        pending = list(pr_resource._DISCOVERY_JOBS.values())
    for future in pending:
        future.result(timeout=budget(5))
    with pr_resource._DISCOVERY_LOCK:
        pr_resource._DISCOVERY_JOBS.clear()
    reset_for_tests()


@pytest.fixture
def repo(tmp_path: Path) -> str:
    """A git checkout whose ``origin`` is on the fake provider's host."""
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "remote", "add", "origin", ORIGIN], cwd=path, check=True)
    return str(path)


def test_pr_urls_resolve_to_the_fake_provider(facet: FakeGitLabFacet) -> None:
    reference = PullRequestRef.from_url(MR)

    assert (reference.provider, reference.host, reference.repository, reference.number) == (
        "gitlab",
        HOST,
        "g/s/p",
        7,
    )


def test_pr_info_runs_the_fake_workspace_info(facet: FakeGitLabFacet, repo: str) -> None:
    info = pr_resource.pr_info(repo)

    assert facet.calls == ["workspace_info"]
    assert info["provider"] == "gitlab"
    assert info["provider_display"]["number_prefix"] == "!"
    assert info["provider_display"]["request_name"] == "merge request"
    assert info["auth"]["hint"] == "Run glab auth login on the host."
    assert info["capabilities"] == facet.capabilities.to_json()
    assert "gh_available" not in info


def test_branch_inference_records_the_pr_and_calls_the_hook(
    facet: FakeGitLabFacet, repo: str
) -> None:
    facet.branch_pr = MR

    info = pr_resource.pr_info(repo, session_id="session")

    assert facet.calls == ["workspace_info", "on_inferred_pr"]
    assert info["selected_pr_url"] == MR
    assert [(pr["url"], pr["title"]) for pr in info["prs"]] == [(MR, "Branch MR")]
    assert SessionPrRegistry("session").list()[0].relationship == "inferred"


def test_attach_verifies_through_the_fake_facet(facet: FakeGitLabFacet, repo: str) -> None:
    info = pr_resource.update_session_pr(repo, "session", MR, "attach")

    assert facet.calls[:2] == ["verify_accessible", "reference_info"]
    assert (info["provider"], info["selected_pr_url"]) == ("gitlab", MR)
    assert [(pr["provider"], pr["relationship"]) for pr in info["prs"]] == [("gitlab", "attached")]
    assert info["prs"][0]["provider_display"] == info["provider_display"]
    with pytest.raises(ValueError, match="glab on the host"):
        pr_resource.update_session_pr(repo, "session", INACCESSIBLE_MR, "attach")
    assert [entry.url for entry in SessionPrRegistry("session").list()] == [MR]


def test_an_association_attach_needs_only_the_facets_access_check(
    facet: FakeGitLabFacet, repo: str
) -> None:
    """A provider whose check reads no status still links; the row's details load later."""
    info = pr_resource.update_session_pr(repo, "session", MR, "attach", reply="association")

    assert facet.calls == ["verify_accessible"]
    assert info["selected_pr_url"] == MR
    assert [(pr["url"], pr["provider"]) for pr in info["prs"]] == [(MR, "gitlab")]
    assert "state" not in info["prs"][0]
    with pytest.raises(ValueError, match="glab on the host"):
        pr_resource.update_session_pr(
            repo, "session", INACCESSIBLE_MR, "attach", reply="association"
        )
    assert [entry.url for entry in SessionPrRegistry("session").list()] == [MR]


def test_unselected_titles_come_from_the_fake_facet(facet: FakeGitLabFacet, repo: str) -> None:
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(MR), PullRequestRef.from_url(OTHER_MR)],
        relationship="created",
        source="test",
    )

    info = pr_resource.pr_info(repo, session_id="session", pr_url=MR)

    assert facet.calls == ["reference_info", "pr_title:8"]
    assert {pr["url"]: pr["title"] for pr in info["prs"]} == {MR: "MR 7", OTHER_MR: "MR 8"}


def test_reads_go_to_the_fake_facet(facet: FakeGitLabFacet, repo: str) -> None:
    pr_resource.update_session_pr(repo, "session", MR, "attach")
    facet.calls.clear()

    assert pr_resource.pr_changed_files(repo, session_id="session")["data"] == []
    diff = pr_resource.pr_diff(repo, session_id="session")
    contents = pr_resource.pr_file_diff(repo, "", "a.py", session_id="session", pr_url=MR)

    assert facet.calls == ["changed_files", "pr_diff", "file_diff"]
    assert diff["unavailable_reason"] == "pr_outside_workspace"
    assert contents["after"] == "new"


def test_preferences_skip_a_facet_without_the_capabilities(
    facet: FakeGitLabFacet, repo: str
) -> None:
    pr_resource.update_session_pr(repo, "session", MR, "attach")

    by_pr = pr_resource.set_pr_preference(
        repo, account="bob", remote="upstream", session_id="session", pr_url=MR
    )
    by_workspace = pr_resource.set_pr_preference(
        repo, account="", remote="upstream", session_id="session"
    )

    assert "set_preference" not in facet.calls
    assert (by_pr["provider"], by_workspace["provider"]) == ("gitlab", "gitlab")


def test_a_shell_create_records_the_mr_that_its_json_output_names(
    facet: FakeGitLabFacet,
) -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": "cd /repo && glab mr create --fill --yes"},
        {"stdout": json.dumps({"iid": 7, "web_url": MR}), "exit_code": 0},
    )

    assert [(ref.provider, ref.url) for ref in refs] == [("gitlab", MR)]
    assert created


@pytest.mark.parametrize(
    "command,created",
    [("glab mr view 8", False), ("glab mr view 8; glab mr create --fill", True)],
)
def test_a_read_keeps_shared_output_from_naming_the_mr(
    facet: FakeGitLabFacet, command: str, created: bool
) -> None:
    result = {"stdout": json.dumps({"iid": 8, "web_url": OTHER_MR})}

    assert extract_prs("Bash", {"command": command}, result) == ([], created)


def test_the_fake_answers_only_for_its_mcp_tool(facet: FakeGitLabFacet) -> None:
    result = {"structuredContent": {"iid": 7, "web_url": MR}}

    refs, created = extract_prs(_MCP_CREATE, {"project": "g/s/p"}, result)

    assert ([ref.url for ref in refs], created) == ([MR], True)
    assert extract_prs("mcp__gitlab__list_merge_requests", {}, result) == ([], False)


def test_legacy_resources_route_a_mixed_provider_session(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner import github_resource as github

    github_url = "https://github.com/example/project/pull/42"
    registry = SessionPrRegistry("mixed-session")
    for timestamp, url in enumerate([github_url, MR], start=1):
        registry.record(
            [PullRequestRef.from_url(url)],
            relationship="created",
            source="test",
            timestamp=timestamp,
        )
    monkeypatch.setattr(github.shutil, "which", lambda _: "/bin/gh")
    monkeypatch.setattr(github._config, "github_account_preference", lambda _: None)
    monkeypatch.setattr(github, "_list_accounts", lambda _: (True, []))
    calls = []

    def gh(args: list[str], **_kwargs) -> tuple[int, str, str]:
        calls.append(args)
        assert HOST not in " ".join(args)
        if args[:2] == ["pr", "view"]:
            assert args[args.index("-R") + 1] == "github.com/example/project"
            return 0, json.dumps({"number": 42, "title": "GitHub PR", "state": "OPEN"}), ""
        if args[:2] == ["pr", "diff"]:
            assert args[-1] == "github.com/example/project"
            return 0, "github patch", ""
        assert args[-1].startswith("repos/example/project/pulls/42/files")
        return 0, json.dumps([[{"filename": "github.py", "status": "modified"}]]), ""

    monkeypatch.setattr(github, "_gh", gh)
    info = github.github_info(repo, session_id="mixed-session")
    assert (info["provider"], info["selected_pr_url"]) == ("gitlab", MR)
    assert {entry["url"]: entry["title"] for entry in info["prs"]} == {
        github_url: "GitHub PR",
        MR: "MR 7",
    }
    info = github.github_info(repo, session_id="mixed-session", pr_url=github_url)
    assert (info["provider"], info["selected_pr_url"]) == ("github", github_url)
    assert {entry["url"] for entry in info["prs"]} == {github_url, MR}

    calls.clear()
    facet.calls.clear()
    assert github.github_changed_files(repo, session_id="mixed-session")["data"] == []
    assert (
        github.github_pr_diff(repo, session_id="mixed-session")["unavailable_reason"]
        == "pr_outside_workspace"
    )
    assert (
        github.github_file_diff(repo, "", "a.py", session_id="mixed-session", pr_url=MR)["after"]
        == "new"
    )
    assert facet.calls == ["changed_files", "pr_diff", "file_diff"]
    assert calls == []

    assert (
        github.github_changed_files(repo, session_id="mixed-session", pr_url=github_url)["data"][
            0
        ]["path"]
        == "github.py"
    )
    assert (
        github.github_pr_diff(repo, session_id="mixed-session", pr_url=github_url)["patch"]
        == "github patch"
    )
    assert len(calls) == 2
    info = github.update_session_pr(repo, "mixed-session", MR, "remove")
    assert (info["provider"], info["selected_pr_url"]) == ("github", github_url)
    assert [entry["url"] for entry in info["prs"]] == [github_url]
    assert [entry.url for entry in registry.list()] == [github_url]


@pytest.mark.parametrize("method", ["load_facet", "titles_available", "pr_title"])
def test_optional_title_failure_keeps_selected_pr_and_healthy_titles(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    selected = "https://github.com/example/project/pull/42"
    healthy = "https://github.com/example/project/pull/43"
    registry = SessionPrRegistry("mixed-session")
    registry.record(
        [PullRequestRef.from_url(url) for url in [selected, healthy, MR]],
        relationship="created",
        source="test",
    )
    registry.update_titles({MR: "Last known MR title"}, timestamp=1)
    before = next(entry for entry in registry.list() if entry.url == MR)
    github = provider_registry.load_facet("github", "pull_requests")
    monkeypatch.setattr(
        github,
        "reference_info",
        lambda _root, ref: {
            "provider": "github",
            "selected_pr_url": ref.url,
            "pr": {"title": "Selected GitHub PR"},
        },
    )
    monkeypatch.setattr(github, "titles_available", lambda _root: True)
    monkeypatch.setattr(
        github,
        "pr_status",
        lambda *_args: (PullRequestStatus("Healthy GitHub title", "OPEN", False), False),
    )

    def broken(*_args):
        raise RuntimeError("External forge unavailable")

    if method == "load_facet":
        original = pr_resource._facet

        def load(provider_id):
            if provider_id == "gitlab":
                broken()
            return original(provider_id)

        monkeypatch.setattr(pr_resource, "_facet", load)
    else:
        monkeypatch.setattr(facet, method, broken)
    info = pr_resource.pr_info(repo, session_id="mixed-session", pr_url=selected)

    assert (info["provider"], info["selected_pr_url"]) == ("github", selected)
    assert {entry["url"]: entry["title"] for entry in info["prs"]} == {
        selected: "Selected GitHub PR",
        healthy: "Healthy GitHub title",
        MR: "Last known MR title",
    }
    assert next(entry for entry in registry.list() if entry.url == MR) == before


@pytest.mark.parametrize("github_origin", [False, True])
def test_every_remote_provider_is_discovered_and_unlink_stays_removed(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch, github_origin: bool
) -> None:
    github_url = "https://github.com/example/project/pull/42"
    github_remote = "https://github.com/example/project.git"
    subprocess.run(["git", "remote", "add", "mirror", github_remote], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "duplicate", ORIGIN], cwd=repo, check=True)
    if github_origin:
        subprocess.run(["git", "remote", "set-url", "origin", github_remote], cwd=repo, check=True)
    github = provider_registry.load_facet("github", "pull_requests")
    ready = Barrier(2, timeout=budget(5))
    calls = []

    def github_info(_root):
        calls.append("github")
        ready.wait()
        return {
            "provider": "github",
            "available": True,
            "pr": {"url": github_url, "title": "GitHub branch PR"},
        }

    original = facet.workspace_info

    def gitlab_info(root):
        ready.wait()
        return original(root)

    facet.branch_pr = MR
    monkeypatch.setattr(facet, "workspace_info", gitlab_info)
    monkeypatch.setattr(github, "workspace_info", github_info)
    monkeypatch.setattr(github, "on_inferred_pr", lambda *_: None)
    monkeypatch.setattr(github, "titles_available", lambda _: True)
    monkeypatch.setattr(
        github, "pr_status", lambda *_: pytest.fail("Discovery already read the title")
    )
    monkeypatch.setattr(
        github,
        "reference_info",
        lambda _root, ref: {
            "provider": "github",
            "selected_pr_url": ref.url,
            "pr": {"url": ref.url, "title": "GitHub branch PR"},
        },
    )

    info = pr_resource.pr_info(repo, session_id="all-providers")

    expected = github_url if github_origin else MR
    assert info["selected_pr_url"] == expected
    assert {pr["url"]: pr["title"] for pr in info["prs"]} == {
        github_url: "GitHub branch PR",
        MR: "Branch MR",
    }
    assert calls == ["github"]
    assert facet.calls.count("workspace_info") == 1
    assert all(pr["relationship"] == "inferred" for pr in info["prs"])
    assert pr_resource.pr_info(repo, session_id="all-providers")["selected_pr_url"] == expected

    monkeypatch.setattr(facet, "workspace_info", original)
    removed = pr_resource.update_session_pr(repo, "all-providers", MR, "remove")
    assert [pr["url"] for pr in removed["prs"]] == [github_url]
    assert [pr["url"] for pr in pr_resource.pr_info(repo, session_id="all-providers")["prs"]] == [
        github_url
    ]
    restored = pr_resource.update_session_pr(repo, "all-providers", MR, "attach")
    assert restored["selected_pr_url"] == MR
    assert {pr["url"] for pr in restored["prs"]} == {github_url, MR}


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("relationship", ["attached", "inferred"])
def test_tracked_provider_does_not_stop_discovery_or_lose_selection_on_failure(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch, failure: bool, relationship
) -> None:
    selected = "https://github.com/example/project/pull/42"
    SessionPrRegistry("mixed-discovery").record(
        [PullRequestRef.from_url(selected)], relationship=relationship, source="user", timestamp=1
    )
    github = provider_registry.load_facet("github", "pull_requests")
    monkeypatch.setattr(
        github,
        "reference_info",
        lambda _root, ref: {
            "provider": "github",
            "selected_pr_url": ref.url,
            "pr": {"url": ref.url, "title": "Selected GitHub PR"},
        },
    )
    monkeypatch.setattr(github, "titles_available", lambda _: True)
    facet.branch_pr = MR
    if failure:

        def unavailable(_root):
            raise RuntimeError("Forge offline")

        monkeypatch.setattr(facet, "workspace_info", unavailable)

    info = pr_resource.pr_info(repo, session_id="mixed-discovery")

    assert info["selected_pr_url"] == selected
    assert {pr["url"] for pr in info["prs"]} == ({selected} if failure else {selected, MR})
    assert SessionPrRegistry("mixed-discovery").list()[0].relationship == relationship
    assert pr_resource.pr_info(repo, session_id="mixed-discovery")["selected_pr_url"] == selected


def test_failing_tracked_provider_keeps_newly_discovered_provider_selectable(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = "https://github.com/example/project/pull/42"
    SessionPrRegistry("failed-selected").record(
        [PullRequestRef.from_url(selected)], relationship="attached", source="user"
    )
    github = provider_registry.load_facet("github", "pull_requests")

    def unavailable(*_args):
        raise RuntimeError("GitHub offline")

    monkeypatch.setattr(github, "reference_info", unavailable)
    monkeypatch.setattr(github, "titles_available", lambda _: False)
    facet.branch_pr = MR

    for _ in range(2):
        info = pr_resource.pr_info(repo, session_id="failed-selected")
        assert info["selected_pr_url"] == selected
        assert info["reason"] == "provider_unavailable"
        assert info["tracking_available"]
        assert {pr["url"] for pr in info["prs"]} == {selected, MR}
    assert pr_resource.pr_info(repo, session_id="failed-selected", pr_url=MR)["pr"]["url"] == MR


@pytest.mark.parametrize("failure", ["on_inferred_pr", "update_titles"])
def test_optional_inferred_metadata_failure_preserves_pr(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    def unavailable(*_args, **_kwargs):
        raise OSError("Metadata store unavailable")

    facet.branch_pr = MR
    monkeypatch.setattr(
        facet if failure == "on_inferred_pr" else SessionPrRegistry, failure, unavailable
    )
    info = pr_resource.pr_info(repo, session_id="metadata-failure")
    assert info["pr"]["url"] == MR
    assert info["selected_pr_url"] == MR
    assert [pr["url"] for pr in info["prs"]] == [MR]


def test_other_provider_warnings_do_not_override_a_successful_empty_lookup(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(
        ["git", "remote", "add", "mirror", "https://github.com/example/project.git"],
        cwd=repo,
        check=True,
    )
    github = provider_registry.load_facet("github", "pull_requests")

    def unavailable(_root):
        raise RuntimeError("Forge offline")

    monkeypatch.setattr(github, "workspace_info", unavailable)
    info = pr_resource.pr_info(repo, session_id="empty-with-failed-mirror")
    assert info["available"] and info["pr"] is None
    assert not info.get("warnings")
    assert any("discovery failed" in warning for warning in info["discovery_warnings"])
    assert info["discovery_incomplete"] is True


@pytest.mark.parametrize("outcome", ["success", "removed", "failure"])
def test_tracked_pr_does_not_wait_for_discovery_and_later_includes_its_result(
    facet: FakeGitLabFacet,
    repo: str,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    selected = "https://github.com/example/project/pull/42"
    registry = SessionPrRegistry("slow-discovery")
    registry.record([PullRequestRef.from_url(selected)], relationship="attached", source="user")
    github = provider_registry.load_facet("github", "pull_requests")
    monkeypatch.setattr(
        github,
        "reference_info",
        lambda _root, ref: {
            "provider": "github",
            "selected_pr_url": ref.url,
            "pr": {"url": ref.url, "title": "Selected GitHub PR"},
        },
    )
    monkeypatch.setattr(github, "titles_available", lambda _: False)
    started, release = Event(), Event()
    calls = []
    original = facet.workspace_info

    def slow_info(root):
        calls.append(root)
        started.set()
        assert release.wait(budget(5))
        if outcome == "failure" and len(calls) == 1:
            raise RuntimeError("Slow secondary provider failure")
        return original(root)

    facet.branch_pr = MR
    monkeypatch.setattr(facet, "workspace_info", slow_info)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(pr_resource.pr_info, repo, session_id="slow-discovery")
        try:
            assert started.wait(budget(1))
            with pr_resource._DISCOVERY_LOCK:
                discovery_jobs = list(pr_resource._DISCOVERY_JOBS.values())
            info = pending.result(timeout=budget(1))
            assert info["selected_pr_url"] == selected
            assert [pr["url"] for pr in info["prs"]] == [selected]
            # A read that missed discovery does not cover the turn the server refreshes for.
            assert info["discovery_incomplete"] is True
            assert (
                pr_resource.pr_info(repo, session_id="slow-discovery")["selected_pr_url"]
                == selected
            )
            assert calls == [repo]
            if outcome == "removed":
                registry.remove(MR)
        finally:
            release.set()
            pending.result(timeout=budget(5))
    for future in discovery_jobs:
        future.result(timeout=budget(2))
    info = pr_resource.pr_info(repo, session_id="slow-discovery")
    assert info["selected_pr_url"] == selected
    assert {pr["url"] for pr in info["prs"]} == (
        {selected, MR} if outcome == "success" else {selected}
    )
    assert info.get("discovery_incomplete") is (True if outcome == "failure" else None)
    if outcome == "failure":
        assert info["discovery_warnings"] == [
            "gitlab pull request discovery failed. Refresh to retry."
        ]
        assert calls == [repo], "Collecting the late warning must not repeat the lookup"
        recovered = pr_resource.pr_info(repo, session_id="slow-discovery")
        with pr_resource._DISCOVERY_LOCK:
            retries = list(pr_resource._DISCOVERY_JOBS.values())
        if retries:
            # A retry slower than the read's collection window is collected by the next read.
            assert recovered["discovery_incomplete"] is True
            for future in retries:
                future.result(timeout=budget(2))
            recovered = pr_resource.pr_info(repo, session_id="slow-discovery")
        assert calls == [repo, repo]
        assert {pr["url"] for pr in recovered["prs"]} == {selected, MR}
        assert not recovered.get("discovery_warnings")
        assert "discovery_incomplete" not in recovered


def test_overlapping_reads_of_one_failed_discovery_each_report_it_incomplete(
    facet: FakeGitLabFacet, repo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = "https://github.com/example/project/pull/42"
    session = "overlapping-discovery"
    SessionPrRegistry(session).record(
        [PullRequestRef.from_url(selected)], relationship="attached", source="user"
    )
    github = provider_registry.load_facet("github", "pull_requests")
    both_started = Barrier(2)

    def reference_info(root: str, ref: PullRequestRef) -> dict[str, Any]:
        # Both reads hold the same background discovery before either collects it.
        with pr_resource._DISCOVERY_LOCK:
            discovery = pr_resource._DISCOVERY_JOBS[(root, session, "gitlab")]
        discovery.result(timeout=budget(5))
        both_started.wait(timeout=budget(5))
        return {"provider": "github", "selected_pr_url": ref.url, "pr": {"url": ref.url}}

    def unavailable(_root: str) -> dict[str, Any]:
        raise RuntimeError("Secondary provider failure")

    monkeypatch.setattr(github, "reference_info", reference_info)
    monkeypatch.setattr(github, "titles_available", lambda _: False)
    monkeypatch.setattr(facet, "workspace_info", unavailable)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = [pool.submit(pr_resource.pr_info, repo, session_id=session) for _ in range(2)]
        infos = [read.result(timeout=budget(10)) for read in reads]
    assert [info.get("discovery_incomplete") for info in infos] == [True, True]
    assert all(pr_resource._DISCOVERY_FAILED not in info for info in infos)


def test_a_checkout_outside_the_workspace_infers_its_pushed_branch_pr(
    facet: FakeGitLabFacet, repo: str
) -> None:
    """A worktree the agent pushed from gets the same branch inference as the workspace."""
    facet.branch_pr = MR

    def git(*argv: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=T", "-c", "user.email=t@t", *argv], cwd=repo, check=True
        )

    git("commit", "-q", "--allow-empty", "-m", "change")
    pr_resource.infer_checkout_pr("session", repo)
    assert facet.calls == []  # nothing pushed yet, so no PR to look up
    git("update-ref", "refs/remotes/origin/topic", "HEAD")  # what a push leaves behind
    pr_resource.infer_checkout_pr("session", repo)
    pr_resource.infer_checkout_pr("session", repo)
    assert facet.calls == ["workspace_info", "on_inferred_pr"]
    [entry] = SessionPrRegistry("session").list()
    assert (entry.url, entry.relationship, entry.source) == (MR, "inferred", "branch")


@pytest.mark.parametrize("relationship", ["attached", "worked_on"])
def test_checkout_inference_keeps_an_existing_association(
    facet: FakeGitLabFacet, repo: str, relationship: Literal["attached", "worked_on"]
) -> None:
    facet.branch_pr = MR
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(MR)], relationship=relationship, source="test"
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "c",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/topic", "HEAD"], cwd=repo, check=True
    )
    pr_resource.infer_checkout_pr("session", repo)
    [entry] = SessionPrRegistry("session").list()
    assert entry.relationship == relationship


def test_a_provider_with_only_the_commit_methods_keeps_its_commit_history() -> None:
    """Through head is a separate facet, so a provider without it still lists commits."""
    from omnigent.runner.git_providers import CommitCompareFacet, CommitsFacet

    class CommitsOnly:
        def commits(self, root: str, reference: object, *, head_sha: str) -> dict[str, object]:
            return {"object": "list", "data": [], "has_more": False}

        def commit_diff(
            self, root: str, reference: object, *, commit_sha: str
        ) -> dict[str, object]:
            return {"object": "session.github.pr_diff", "patch": ""}

    assert isinstance(CommitsOnly(), CommitsFacet)
    assert not isinstance(CommitsOnly(), CommitCompareFacet)
