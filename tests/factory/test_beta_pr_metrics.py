"""Bounded PR derivation, resumable rebuilds and caller-reported line counts."""

from __future__ import annotations

import asyncio
import json
import random
import re
import string
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from omnigent.db import compression, envelope
from omnigent.db.beta_factory_models import (
    BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES,
    SqlBetaFactoryDoc,
)
from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, SqlConversationMetadata, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.factory import ticket_store, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.beta import kinds, pr_metrics, pr_metrics_build
from omnigent.factory.beta.pr_metrics import (
    RecordLineStats,
    canonical_pr_url,
    pr_key,
    record,
)
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaRateLimitError,
    BetaStoreError,
    BetaValueTooLargeError,
    Doc,
    SqlAlchemyBetaFactoryStore,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_outputs import pull_request_url
from omnigent.factory.ticket_store import EventActor
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.session_pull_requests import parse_reports
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.session_pull_request_store import (
    FetchedState,
    PullRequestReport,
    SessionPullRequests,
    SessionPullRequestStore,
    StoredPullRequest,
)
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import (
    COUNTS,
    URL,
    FakeClock,
    _docs,
    _project,
    _session,
    record_doc_reads,
    recorded_build_budget,
    snapshot_key,
    snapshot_page,
)
from tests.factory._beta_helpers import finish_pr_refresh as refresh

SHA = "a" * 40


@pytest.fixture
def runtime(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str
) -> Iterator[FactoryRuntime]:
    SqlAlchemyProjectStore(db_uri).create(project, "PR board", None)
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    factory.settings.update(project, actor_user_id=None, changes={"enabled": True})
    factory._stores["beta"] = store
    yield factory
    factory.close()


def _ticket(
    runtime: FactoryRuntime, project: str, url: str | None = URL, *, done: bool = True
) -> str:
    entity = _project(runtime, project)
    caller = FactoryCaller(None, entity, LEVEL_MANAGE)
    ticket = tickets.create_ticket(runtime, caller, title="Ship a change")["id"]
    if url is not None:
        runtime.tickets.append_event(
            project,
            ticket,
            kind="output",
            actor=EventActor(),
            payload={"type": "pull_request", "url": url},
        )
    if done:
        tickets.update_ticket(runtime, caller, ticket, stage_id="done")
    return ticket


def refreshed_items(runtime: FactoryRuntime, project: str) -> dict[str, Any]:
    """Inspect the served rows produced by the actual bounded builder."""
    refresh(runtime, _project(runtime, project))
    page = snapshot_page(runtime.beta, project)
    assert page.next_cursor is None
    return {row.key.rsplit(":", 1)[-1]: row.payload["item"] for row in page.items}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("HTTPS://EXAMPLE.COM/team/repo/pull/7", URL),
        (URL + "/files", URL),
        (URL + "/commits?x=1#comment", URL),
        (URL + "?x=1", URL),
        (URL + "/", URL),
        ("HTTPS://EXAMPLE.COM/Team/Repo/pull/7", URL),
        ("https://example.com/Team/Repo/pull/7/files", URL),
        (
            "https://example.com/Team/Repo/pull-requests/7",
            "https://example.com/Team/Repo/pull-requests/7",
        ),
        (
            "https://code.example.com/a/b/pull/7x/r/pull-requests/5",
            "https://code.example.com/a/b/pull/7x/r/pull-requests/5",
        ),
        ("https://github.com:443/Team/Repo/pull/7", "https://github.com/team/repo/pull/7"),
        ("https://github.com/Team/Repo/pull/7", "https://github.com/team/repo/pull/7"),
        ("https://github.com:443/O/R/pull/7/files", "https://github.com/o/r/pull/7"),
        pytest.param(
            "https://forge.example.test/Team/Repo/pull/7/files?view=diff",
            "https://forge.example.test/team/repo/pull/7",
            id="configured-provider",
        ),
        (
            "https://gitlab.com/Team/Repo/-/merge_requests/7",
            "https://gitlab.com/team/repo/-/merge_requests/7",
        ),
        (
            "https://gitlab.com/Team/Repo/-/merge_requests/7/files",
            "https://gitlab.com/team/repo/-/merge_requests/7",
        ),
        (
            "https://dev.azure.com/Team/Project/_git/Repo/pullrequest/7",
            "https://dev.azure.com/team/project/_git/repo/pullrequest/7",
        ),
        (
            "https://dev.azure.com/Team/Project/_git/Repo/pullrequest/7/files",
            "https://dev.azure.com/team/project/_git/repo/pullrequest/7",
        ),
        ("http://example.com:80/Team/Repo/pull/7", "http://example.com/Team/Repo/pull/7"),
        ("https://example.com:8443/Team/Repo/pull/7", "https://example.com:8443/Team/Repo/pull/7"),
        ("https://[::1]:443/Team/Repo/pull/7", "https://[::1]/Team/Repo/pull/7"),
        ("https://[::1]:8443/Team/Repo/pull/7", "https://[::1]:8443/Team/Repo/pull/7"),
        (
            "https://gitlab.com/Team/Space/pull/42/Repo/-/merge_requests/7",
            "https://gitlab.com/team/space/pull/42/repo/-/merge_requests/7",
        ),
        (
            "https://gitlab.com/Team/Space/pull/42/Other/-/merge_requests/9",
            "https://gitlab.com/team/space/pull/42/other/-/merge_requests/9",
        ),
        (
            "https://gitlab.com/Team/Space/pull/42/Repo/-/merge_requests/7/diffs",
            "https://gitlab.com/team/space/pull/42/repo/-/merge_requests/7",
        ),
        (
            "https://gitlab.com/Team/Space/pull/42/Other/-/merge_requests/9/commits?x=1#comment",
            "https://gitlab.com/team/space/pull/42/other/-/merge_requests/9",
        ),
        (
            "https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7",
            "https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7",
        ),
        (
            "https://code.example.com/Team/Space/pull/42/Other/-/merge_requests/9",
            "https://code.example.com/Team/Space/pull/42/Other/-/merge_requests/9",
        ),
        (
            "https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7/files",
            "https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7",
        ),
        (
            "https://code.example.com/Team/Space/pull/42/Other/-/merge_requests/9/diffs",
            "https://code.example.com/Team/Space/pull/42/Other/-/merge_requests/9",
        ),
        (
            "https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7/commits?x=1#comment",
            "https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7",
        ),
    ],
)
def test_urls_use_provider_identities_and_preserve_generic_repository_case(
    url: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "forge.example.test")
    assert canonical_pr_url(url) == expected


@pytest.mark.parametrize(
    "invalid_url",
    [
        pytest.param("https://[::1/team/repo/pull/7", id="authority-bracket"),
        pytest.param("https://example.com:bad/team/repo/pull/7", id="authority-port"),
        pytest.param("https://example.com:65536/team/repo/pull/7", id="authority-port-range"),
        pytest.param(URL + "oops", id="numeric-suffix"),
        pytest.param(URL + "oops/files?view=diff", id="numeric-suffix-subpath"),
        pytest.param("https://github.com/team/repo/pull/7oops", id="github-numeric-suffix"),
        pytest.param(
            "https://gitlab.com/team/repo/-/merge_requests/7oops", id="gitlab-numeric-suffix"
        ),
        pytest.param(
            "https://dev.azure.com/team/project/_git/repo/pullrequest/7oops",
            id="azure-numeric-suffix",
        ),
        pytest.param(
            "https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7oops/diffs",
            id="unconfigured-first-numeric-suffix",
        ),
        pytest.param(
            "https://code.example.com/Team/Space/pull/42/Other/-/merge_requests/9oops/diffs",
            id="unconfigured-second-numeric-suffix",
        ),
    ],
)
def test_invalid_pr_urls_are_rejected(invalid_url: str) -> None:
    with pytest.raises(BetaStoreError):
        canonical_pr_url(invalid_url)


def test_pr_keys_preserve_canonical_identity_and_distinct_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(pr_key(URL)) == 32
    assert pr_key("https://example.com/Team/Repo/pull-requests/7") != pr_key(
        "https://example.com/team/repo/pull-requests/7"
    )
    assert pr_key("https://code.example.com/Team/Space/Repo/-/merge_requests/7") != pr_key(
        "https://code.example.com/team/space/repo/-/merge_requests/7"
    )
    assert pr_key("https://gitlab.com/Team/Space/pull/42/Repo/-/merge_requests/7") != pr_key(
        "https://gitlab.com/Team/Space/pull/42/Other/-/merge_requests/9"
    )
    assert pr_key("https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7") != pr_key(
        "https://code.example.com/Team/Space/pull/42/Other/-/merge_requests/9"
    )
    hosts = ["forge-z.example.test", "forge-a.example.test"]
    monkeypatch.setattr(pr_metrics_build.EnvInstances, "hosts_for", lambda self, provider: hosts)
    fingerprint = pr_metrics_build._normalization_fingerprint()
    hosts.reverse()
    assert pr_metrics_build._normalization_fingerprint() == fingerprint
    monkeypatch.setattr(
        pr_metrics_build, "NORMALIZATION_VERSION", pr_metrics_build.NORMALIZATION_VERSION + 1
    )
    assert pr_metrics_build._normalization_fingerprint() != fingerprint


@pytest.mark.parametrize(
    ("section", "change"),
    [
        ("ticket", {"events": True}),
        ("ticket", {"events": -1}),
        ("ticket", {"skips": 0.5}),
        ("ticket", {"created_at": "1"}),
        ("ticket", {"next": "0:" + "b" * 32 + "\n"}),
        ("ticket", {"id": "not-an-id"}),
        ("ticket", {"extra": 0}),
        ("cleanup", {"rows": 1}),
        ("cleanup", {"generation": "not-an-id"}),
        ("cleanup", {"extra": False}),
    ],
)
def test_saved_build_rejects_malformed_nested_progress(
    section: str, change: dict[str, Any]
) -> None:
    ticket = {
        "id": "a" * 32,
        "created_at": 1,
        "stage": None,
        "next": None,
        "moved_at": None,
        "events": 0,
        "skips": 0,
    }
    cleanup = {"generation": "b" * 32, "rows": True}
    state = pr_metrics_build.BuildState(
        generation="c" * 32,
        started_at=1,
        done_stages=["done"],
        ticket=ticket,
        cleanup=[cleanup],
    ).model_dump()
    assert state["ticket"] == ticket and state["cleanup"] == [cleanup]
    state[section] = {**ticket, **change} if section == "ticket" else [{**cleanup, **change}]
    with pytest.raises(ValidationError):
        pr_metrics_build.BuildState.model_validate(state)


@pytest.mark.parametrize(
    ("url", "output_url", "canonical", "gitlab_configuration"),
    [
        pytest.param(URL, URL, URL, "", id="example.com"),
        pytest.param(URL, URL + "/pull/8", URL, "", id="ticket-pr-subpath-is-trimmed-on-intake"),
        pytest.param(
            "https://github.com/team/repo/pull/7",
            "https://github.com/Team/Repo/pull/7",
            "https://github.com/team/repo/pull/7",
            "",
            id="github.com",
        ),
        pytest.param(
            "https://forge.example.test/Team/Repo/pull/7",
            "https://forge.example.test/Team/Repo/pull/7",
            "https://forge.example.test/team/repo/pull/7",
            "",
            id="unconfigured-provider-shaped",
        ),
        pytest.param(
            "https://code.example.com/a/b/pull/7x/r/pull-requests/5",
            "https://code.example.com/a/b/pull/7x/r/pull-requests/5",
            "https://code.example.com/a/b/pull/7x/r/pull-requests/5",
            "",
            id="accepted-ticket-alias-namespace",
        ),
        pytest.param(
            "https://code.example.test/team/space/pull/42/repo/-/merge_requests/7",
            "https://code.example.test/team/space/pull/42/repo/-/merge_requests/7",
            "https://code.example.test/team/space/pull/42/repo/-/merge_requests/7",
            "matching",
            id="custom-gitlab-matching-host-and-server",
        ),
        pytest.param(
            "https://code.example.test/team/space/pull/42/repo/-/merge_requests/7",
            "https://code.example.test/team/space/pull/42/repo/-/merge_requests/7",
            "https://code.example.test/team/space/pull/42",
            "host-only",
            id="custom-gitlab-host-only-lossy-ticket-intake",
        ),
    ],
)
def test_both_sources_deduplicate_and_the_strongest_session_claim_wins(
    runtime: FactoryRuntime,
    project: str,
    url: str,
    output_url: str,
    canonical: str,
    gitlab_configuration: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_hosts = (
        frozenset({"code.example.test"}) if gitlab_configuration == "matching" else frozenset()
    )
    monkeypatch.setattr(
        pr_metrics.EnvInstances,
        "hosts_for",
        lambda self, provider: server_hosts if provider == "gitlab" else frozenset(),
    )
    if gitlab_configuration:
        with monkeypatch.context() as host:
            host.setattr(
                pr_metrics.EnvInstances,
                "hosts_for",
                lambda self, provider: (
                    frozenset({"code.example.test"}) if provider == "gitlab" else frozenset()
                ),
            )
            resolved = pr_metrics.resolve_pr_url(url)
            assert resolved is not None and resolved.provider == "gitlab" and resolved.url == url
    # Ticket intake trims PR subpages before the builder reads the stored output.
    stored_output_url = pull_request_url(output_url)
    assert stored_output_url == canonical
    session_canonical = canonical_pr_url(url)
    split = gitlab_configuration == "host-only"
    assert (session_canonical != canonical) is split
    suffix = "?_a=files" if "/pullrequest/" in url else "/files"
    attached = _session(runtime, project, url + suffix, relationship="attached")
    created = _session(runtime, project, url)
    _session(runtime, project, url + "8", state="OPEN")
    first = _ticket(runtime, project, stored_output_url)
    second = _ticket(runtime, project, stored_output_url + "?tab=checks")
    _ticket(runtime, project, url + "9", done=False)
    _ticket(runtime, project, None)
    assert refresh(runtime, _project(runtime, project))["count"] == 1 + split
    page = snapshot_page(runtime.beta, project)
    assert page.next_cursor is None and len(page.items) == 1 + split
    by_key = {row.key.rsplit(":", 1)[-1]: row.payload["item"] for row in page.items}
    assert set(by_key) == {pr_key(canonical), pr_key(session_canonical)}
    item = by_key[pr_key(canonical)]
    assert item["url"] == canonical
    assert created != attached
    assert item["session_id"] == (None if split else created)
    assert set(item["ticket_ids"]) == {first, second}
    assert item["ticket_count"] == 2
    assert item["merged_at"] == min(
        event.created_at
        for ticket in (first, second)
        for event in runtime.tickets.list_events(project, ticket).items
        if event.kind == "updated" and event.payload.get("changes", {}).get("stage_id") == "done"
    )
    if split:
        # Intake already discarded the suffix; a rebuild cannot recover its provider identity.
        session_item = by_key[pr_key(session_canonical)]
        assert session_item["url"] == session_canonical
        assert session_item["session_id"] == created
        assert session_item["ticket_ids"] == [] and session_item["ticket_count"] == 0


def test_equal_rank_session_claims_use_time_then_id_in_either_order(
    runtime: FactoryRuntime, project: str
) -> None:
    source = StoredPullRequest(
        URL, "github", "example.com", "team/repo", 7, "created", 10, 30, state="MERGED"
    )
    claims = [
        ("1" * 32, SessionPullRequests([replace(source, first_seen_at=20)], synced=True)),
        ("3" * 32, SessionPullRequests([source], synced=True)),
        ("2" * 32, SessionPullRequests([source], synced=True)),
    ]
    for ordered in (claims, list(reversed(claims))):
        assert (
            min(ordered, key=lambda pair: pr_metrics._session_claim(pair[0], pair[1].entries[0]))[
                0
            ]
            == "2" * 32
        )
    sessions = [_session(runtime, project) for _ in range(3)]
    assert refreshed_items(runtime, project)[pr_key(URL)]["session_id"] == min(sessions)
    assert runtime.conversation_store is not None
    prs = SessionPullRequestStore(runtime.conversation_store.storage_location)
    older = max(sessions)
    saved = prs.apply_report(
        older,
        [PullRequestReport(URL, "github", "example.com", "team/repo", 7, "created", 0, 2)],
    )
    assert saved is not None and saved.entries[0].first_seen_at == 0
    assert refreshed_items(runtime, project)[pr_key(URL)]["session_id"] == older


def test_undated_session_prs_stay_undated_and_other_projects_and_workspaces_do_not_count(
    runtime: FactoryRuntime, project: str
) -> None:
    _session(runtime, project)
    _session(runtime, uuid.uuid4().hex, URL + "8")
    with workspace_scope(7):
        _session(runtime, project, URL + "9")
    assert [item["merged_at"] for item in refreshed_items(runtime, project).values()] == [None]


def test_only_a_done_ticket_with_a_recorded_move_and_pr_output_counts(
    runtime: FactoryRuntime, project: str
) -> None:
    expected = _ticket(runtime, project)
    raw = runtime.tickets.create_ticket(
        project, title="Imported", description="", stage_id="done", actor=EventActor()
    )
    runtime.tickets.append_event(
        project,
        raw.id,
        kind="output",
        actor=EventActor(),
        payload={"type": "pull_request", "url": URL + "8"},
    )
    qualifying = _ticket(runtime, project, None)
    runtime.tickets.append_event(
        project,
        qualifying,
        kind="output",
        actor=EventActor(),
        payload={"type": "link", "url": URL + "9"},
    )
    items = refreshed_items(runtime, project)
    assert set(items) == {pr_key(URL)}
    assert items[pr_key(URL)]["ticket_ids"] == [expected]


def test_refresh_replaces_stale_rows_and_keeps_a_marker(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
) -> None:
    from omnigent.factory.beta import pr_metrics_build

    entity = _project(runtime, project)
    ticket = _ticket(runtime, project)
    assert runtime.beta.get_doc(project, "merged_prs_refresh", "refresh") is None
    assert refresh(runtime, entity)["count"] == 1
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload["complete"] is True
    key = snapshot_key(runtime.beta, project, pr_key(URL))
    expected = runtime.beta.get_doc(project, "merged_prs", key)
    assert expected is not None
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.workspace_id == 0,
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == kinds.DOC_KINDS["merged_prs"].code,
                SqlBetaFactoryDoc.doc_key == key.encode(),
            )
            .values(payload={"url": URL})
        )
    assert snapshot_page(runtime.beta, project).unreadable == 1
    assert refresh(runtime, entity)["complete"] is True
    repaired = runtime.beta.get_doc(
        project, "merged_prs", snapshot_key(runtime.beta, project, pr_key(URL))
    )
    assert repaired.payload == expected.payload
    assert runtime.beta.get_doc(project, "merged_prs", key) is None
    assert _docs(db_uri, project, kinds.DOC_KINDS["merged_prs"].code)[key.encode()][0] == {
        "url": URL
    }
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), ticket, stage_id="open"
    )
    assert refresh(runtime, entity)["count"] == 0
    assert snapshot_page(runtime.beta, project).items == []
    monkeypatch.setitem(
        kinds.DOC_KINDS, "merged_prs", replace(kinds.DOC_KINDS["merged_prs"], cap=4)
    )
    monkeypatch.setattr(pr_metrics_build, "URL_MAX", 2)
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), ticket, stage_id="done"
    )
    stale = _ticket(runtime, project, URL + "8")
    assert refresh(runtime, entity)["count"] == 2
    retained = runtime.beta.get_doc(
        project, "merged_prs", snapshot_key(runtime.beta, project, pr_key(URL))
    )
    old_generation = retained.key.split(":")[0]
    stale_key = f"{old_generation}:".encode() + b"f" * 32
    assert retained.key.encode() < stale_key
    old_stale = snapshot_key(runtime.beta, project, pr_key(URL + "8"))
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.workspace_id == 0,
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == kinds.DOC_KINDS["merged_prs"].code,
                SqlBetaFactoryDoc.doc_key == old_stale.encode(),
            )
            .values(doc_key=stale_key, payload={"url": URL + "8"})
        )
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), stale, stage_id="open"
    )
    _ticket(runtime, project, URL + "9")
    assert snapshot_page(runtime.beta, project).unreadable == 1
    first = snapshot_page(runtime.beta, project, limit=1)
    assert first.raw_keys == (retained.key.encode(),) and first.next_cursor
    later = snapshot_page(runtime.beta, project, after=first.next_cursor, limit=1)
    assert later.raw_keys == (stale_key,) and later.unreadable == 1
    assert later.next_cursor is None
    with monkeypatch.context() as patch:
        patch.setattr(pr_metrics_build, "BATCH", 1)

        def no_reset(*_args: Any, **_kwargs: Any) -> Any:
            pytest.fail("A valid served generation entered reset")

        patch.setattr(pr_metrics_build.Builder, "reset_prs", no_reset)
        patch.setattr(pr_metrics_build.Builder, "reset_staging", no_reset)
        completed = refresh(runtime, entity)
        assert completed["complete"] is True and completed["count"] == 2
        assert {
            doc.payload["item"]["url"] for doc in snapshot_page(runtime.beta, project).items
        } == {URL, URL + "9"}
        current = runtime.beta.get_doc(
            project, "merged_prs", snapshot_key(runtime.beta, project, pr_key(URL))
        )
        assert current.payload == retained.payload
        # A replaced generation remains readable until the next build drains its keys.
        assert runtime.beta.get_doc(project, "merged_prs", retained.key) == retained
        # The next build drains replaced rows in small pages, including the later damaged row.
        for _ in range(10):
            if stale_key not in _docs(db_uri, project, kinds.DOC_KINDS["merged_prs"].code):
                break
            pr_metrics.refresh(runtime, entity)
    physical = _docs(db_uri, project, kinds.DOC_KINDS["merged_prs"].code)
    assert set(physical) == {
        f"{completed['generation']}:{pr_key(url)}".encode() for url in (URL, URL + "9")
    }
    assert stale_key not in physical
    assert {
        key: value[0]["n"]
        for key, value in _docs(db_uri, project, kinds.COUNTER_KIND_CODE).items()
    } == {
        kinds.DOC_KINDS["merged_prs"].code.to_bytes(2, "big"): 2,
        kinds.DOC_KINDS["merged_prs_refresh"].code.to_bytes(2, "big"): 1,
        kinds.DOC_KINDS["merged_prs_staging"].code.to_bytes(2, "big"): 0,
        b"total": 3,
    }

    head = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload
    queued = [{"generation": digit * 32, "rows": True} for digit in ("1", "2", "3")]
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {**head, "cleanup": queued})
    name = pr_metrics._writer_name(project)
    runtime.beta.acquire_lease(name, "setup-cleanup", 60, state={"v": 2})
    runtime.beta.release_lease(name, "setup-cleanup")

    def no_sources(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("A full cleanup queue started a build")

    with monkeypatch.context() as patch:
        patch.setattr(SessionPullRequestStore, "read_many", no_sources)
        cleanup = pr_metrics.refresh(runtime, entity)
    assert cleanup["building"] is True and cleanup["progress"]["phase"] == "cleanup"
    assert cleanup["generation"] == head["generation"]
    assert _docs(db_uri, project, kinds.DOC_KINDS["merged_prs"].code) == physical


def test_refresh_recovers_a_lost_head_with_bounded_cleanup(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
) -> None:
    from omnigent.factory.beta import pr_metrics_build

    entity = _project(runtime, project)
    _ticket(runtime, project)
    _ticket(runtime, project, URL + "9")
    assert refresh(runtime, entity)["count"] == 2
    test_cap = 2 * pr_metrics_build.BATCH + 1
    monkeypatch.setitem(
        kinds.DOC_KINDS, "merged_prs", replace(kinds.DOC_KINDS["merged_prs"], cap=2 * test_cap)
    )
    monkeypatch.setattr(pr_metrics_build, "URL_MAX", test_cap)
    urls = [
        URL,
        URL + "9",
        *[URL + str(number) for number in range(10_000, 10_000 + test_cap - 2)],
    ]
    conversations = runtime.conversation_store
    assert conversations is not None
    prs = SessionPullRequestStore(conversations.storage_location)
    for start in range(0, len(urls), 40):
        batch = urls[start : start + 40]
        session = _session(runtime, project, batch[0])
        reports = parse_reports(
            [
                {
                    "url": url,
                    "provider": "github",
                    "host": "example.com",
                    "repository": "team/repo",
                    "number": int(url.rsplit("/", 1)[1]),
                    "relationship": "created",
                    "first_seen_at": 1,
                    "last_seen_at": 2,
                }
                for url in batch
            ]
        )
        linked = prs.apply_report(
            session,
            reports,
            fetched=[
                FetchedState(url, int(url.rsplit("/", 1)[1]), "MERGED", False) for url in batch
            ],
            requested_at=20,
            complete=True,
        )
        assert (
            linked is not None
            and len(linked.entries) == len(batch)
            and all(pr.state == "MERGED" for pr in linked.entries)
        )
    orphan = "e" * 32
    # Three reset pages suffice; the rebuilt inventory still reaches the full output cap.
    orphan_count = 2 * pr_metrics_build.BATCH + 1
    for index in range(orphan_count):
        clock.now += 1
        runtime.beta.put_doc(
            project, "merged_prs", f"{orphan}:{index:032x}", {"v": 1, "url": "unused"}
        )
    runtime.beta.put_doc(
        project, "merged_prs_staging", f"{orphan}:{'d' * 32}:{'0' * 32}", {"v": 1}
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == 103,
                SqlBetaFactoryDoc.doc_key == f"{orphan}:{0:032x}".encode(),
            )
            .values(payload=sa.type_coerce(b"damaged", sa.LargeBinary))
        )
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == 103,
                SqlBetaFactoryDoc.doc_key == f"{orphan}:{orphan_count - 1:032x}".encode(),
            )
            .values(doc_key=b"\xff" * 17)
        )
    assert runtime.beta.delete_doc(project, "merged_prs_refresh", "refresh") is True
    step = pr_metrics.refresh
    engines = [runtime.beta._engine, get_or_create_engine(db_uri)]
    session_progress: list[int] = []

    def paced_step(factory: Any, target: Any) -> Any:
        clock.now += 1
        with recorded_build_budget(engines) as budget:
            try:
                result = step(factory, target)
                if result.get("progress") and result["progress"]["phase"] == "tickets":
                    session_progress.append(result["progress"]["sources_read"])
                return result
            finally:
                assert (
                    budget["reads"] <= 600 and budget["writes"] <= 200 and budget["deletes"] <= 200
                )

    deleted = 0
    remove = runtime.beta.delete_doc_by_raw_key

    def stop_reset(*args: Any, **kwargs: Any) -> Any:
        nonlocal deleted
        result = remove(*args, **kwargs)
        if args[1] == "merged_prs" and result:
            deleted += 1
            if deleted == 3:
                raise BetaRateLimitError(
                    "Reset paused after committed deletes", retry_after_seconds=1
                )
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pr_metrics, "refresh", paced_step)
        with patch.context() as fault:
            fault.setattr(runtime.beta, "delete_doc_by_raw_key", stop_reset)
            with pytest.raises(BetaRateLimitError, match="Reset paused"):
                pr_metrics.refresh(runtime, entity)
        reset = refresh(runtime, entity)
        assert reset["count"] == test_cap and reset["complete"] is True
        assert len(_docs(db_uri, project, 103)) == test_cap
        assert _docs(db_uri, project, 119) == {}
        assert all(
            not key.startswith((orphan + ":").encode()) for key in _docs(db_uri, project, 103)
        )
        again = refresh(runtime, entity)
        assert again["count"] == test_cap and again["generation"] != reset["generation"]
        assert len(_docs(db_uri, project, 103)) == 2 * test_cap
        assert min(session_progress) == (len(urls) + 39) // 40


def test_closed_gate_preserves_refresh_and_refuses_line_stats_without_sql(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity = _project(runtime, project)
    _ticket(runtime, project)
    replacement = _ticket(runtime, project, URL + "9")
    assert refresh(runtime, entity)["count"] == 2
    store = runtime.beta
    monkeypatch.setattr(store, "_gate", runtime.beta_open)
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), replacement, stage_id="open"
    )
    marker = store.get_doc(project, "merged_prs_refresh", "refresh")
    runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
    assert _project(runtime, project) is not None
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(BetaStoreError, match="Factory is off"):
            refresh(runtime, entity)
        with pytest.raises(BetaStoreError, match="Factory is off"):
            record(runtime, project, {"stats": [COUNTS]})
    assert statements == []
    runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
    assert _project(runtime, project) is not None
    assert store.get_doc(project, "merged_prs_refresh", "refresh") == marker
    assert store.get_doc(project, "line_stats", SHA) is None


@pytest.mark.parametrize(
    "gate_phase",
    [
        "inventory",
        "deletion",
        "initial_checkpoint",
        "event_checkpoint",
        "after_row",
        "after_staging",
        "after_delete",
        "checkpoint",
        "damaged_state",
        "legacy_partial",
        "legacy_normalization",
        "normalization_version",
        "provider_apply",
        "provider_count",
        "staging_version",
        "staging_url",
        "staging_envelope",
        "building_version",
        "building_envelope",
        "count_version",
        "count_envelope",
    ],
)
def test_refresh_refuses_gate_interruptions_and_retries(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    gate_phase: str,
    db_uri: str,
    clock: FakeClock,
) -> None:
    entity = _project(runtime, project)
    provider_change = gate_phase.startswith("provider_")
    intermediate = gate_phase.startswith(("staging_", "building_", "count_"))
    retained_url = (
        "https://forge.example.test/Team/Repo/-/merge_requests/7" if provider_change else URL
    )
    if provider_change:
        monkeypatch.delenv("OMNIGENT_GIT_PROVIDER_GITLAB_HOSTS", raising=False)
    retained_ticket = _ticket(runtime, project, retained_url)
    replacement = _ticket(runtime, project, URL + "9")
    if gate_phase == "event_checkpoint":
        _ticket(runtime, project, None)
    assert refresh(runtime, entity)["count"] == 2
    # Use settings and a fresh project read to reproduce another request updating the gate.
    store = runtime.beta
    monkeypatch.setattr(store, "_gate", runtime.beta_open)
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), replacement, stage_id="open"
    )
    marker_before = store.get_doc(project, "merged_prs_refresh", "refresh")
    runtime.tickets.append_event(
        project,
        retained_ticket,
        kind="output",
        actor=EventActor(),
        payload={"type": "pull_request", "url": "not a URL"},
    )
    extra_urls = (
        {URL + str(index) for index in range(100, 117)}
        if gate_phase in {"after_row", "after_delete"}
        else set()
    )
    for url in sorted(extra_urls):
        runtime.tickets.append_event(
            project,
            retained_ticket,
            kind="output",
            actor=EventActor(),
            payload={"type": "pull_request", "url": url},
        )
    if gate_phase == "after_staging":
        # Repeated canonical identities span several event pages and must apply once.
        for index in range(2 * pr_metrics_build.BATCH + 1):
            runtime.tickets.append_event(
                project,
                retained_ticket,
                kind="output",
                actor=EventActor(),
                payload={"type": "pull_request", "url": retained_url + f"/files?page={index}"},
            )
    method = (
        ("put_doc" if gate_phase.startswith("building_") else "checkpoint_lease")
        if intermediate
        else {
            "inventory": "list_docs",
            "deletion": "delete_doc_by_raw_key",
            "initial_checkpoint": "get_doc",
            "event_checkpoint": "list_events",
            "after_row": "put_doc",
            "after_staging": "put_doc",
            "after_delete": "delete_doc_by_raw_key",
            "checkpoint": "checkpoint_lease",
            "damaged_state": "put_doc",
            "legacy_partial": "put_doc",
            "legacy_normalization": "put_doc",
            "normalization_version": "put_doc",
            "provider_apply": "checkpoint_lease",
            "provider_count": "checkpoint_lease",
        }[gate_phase]
    )
    target = runtime.tickets if gate_phase == "event_checkpoint" else store
    original = getattr(target, method)
    interrupted: list[bool] = []
    closed_at: list[int] = []

    def interrupt(*args: Any, **kwargs: Any) -> Any:
        if intermediate:
            result = original(*args, **kwargs)
            phase = "apply" if gate_phase.startswith("staging_") else "count"
            if not interrupted and (
                (
                    gate_phase.startswith("building_")
                    and args[1] == "merged_prs"
                    and args[3]["item"]["url"] == retained_url
                )
                or (
                    not gate_phase.startswith("building_")
                    and kwargs.get("state", {}).get("phase") == phase
                )
            ):
                interrupted.append(True)
                head = store.get_doc(project, "merged_prs_refresh", "refresh")
                kind = "merged_prs_staging" if phase == "apply" else "merged_prs"
                staged = store.list_docs(
                    project, kind, prefix=head.payload["building_generation"] + ":"
                ).items
                assert staged
                doc = staged[0]
                if gate_phase.endswith("envelope"):
                    with get_or_create_engine(db_uri).begin() as connection:
                        connection.execute(
                            sa.update(SqlBetaFactoryDoc)
                            .where(
                                SqlBetaFactoryDoc.workspace_id == 0,
                                SqlBetaFactoryDoc.project_id == project,
                                SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[kind].code,
                                SqlBetaFactoryDoc.doc_key == doc.key.encode(),
                            )
                            .values(payload=sa.type_coerce(b"unreadable envelope", sa.LargeBinary))
                        )
                else:
                    changes = {"url": "not a URL"} if gate_phase.endswith("url") else {"v": 2}
                    # Use the real store outside the spy to alter only intermediate data.
                    type(store).put_doc(store, project, kind, doc.key, {**doc.payload, **changes})
                raise BetaRateLimitError(
                    "Interrupted step with damaged intermediate data", retry_after_seconds=1
                )
            return result
        if gate_phase in {"initial_checkpoint", "event_checkpoint"}:
            result = original(*args, **kwargs)
            if not interrupted and (
                gate_phase == "initial_checkpoint"
                or not any(event.kind == "output" for event in result.items)
            ):
                interrupted.append(True)
                runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
                assert _project(runtime, project) is not None and not runtime.beta_open(project)
                closed_at.append(len(statements))
            return result
        if provider_change:
            result = original(*args, **kwargs)
            if not interrupted and kwargs.get("state", {}).get("phase") == gate_phase.removeprefix(
                "provider_"
            ):
                interrupted.append(True)
                monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITLAB_HOSTS", "forge.example.test")
                raise BetaRateLimitError(
                    "Interrupted step after provider change", retry_after_seconds=1
                )
            return result
        if gate_phase in {"inventory", "deletion"}:
            interrupted.append(True)
            runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
            assert _project(runtime, project) is not None and runtime.beta_open(project) is False
            closed_at.append(len(statements))
            return original(*args, **kwargs)
        if gate_phase == "checkpoint":
            state = kwargs.get("state", {})
            if not interrupted and state.get("phase") == "ticket_cleanup":
                interrupted.append(True)
                raise BetaRateLimitError(
                    "Interrupted step before checkpoint", retry_after_seconds=1
                )
            return original(*args, **kwargs)
        if (
            gate_phase
            in {
                "after_row",
                "damaged_state",
                "legacy_partial",
                "legacy_normalization",
                "normalization_version",
            }
            and args[1] == "merged_prs"
        ):
            head = store.get_doc(project, "merged_prs_refresh", "refresh")
            assert head.payload["building_generation"] == args[2].split(":")[0]
            assert kwargs.get("lease") is not None
        result = original(*args, **kwargs)
        kind = (
            "merged_prs"
            if gate_phase
            in {
                "after_row",
                "damaged_state",
                "legacy_partial",
                "legacy_normalization",
                "normalization_version",
            }
            else "merged_prs_staging"
        )
        if (
            args[1] == kind
            and result
            and not interrupted
            and (gate_phase != "after_staging" or args[3]["url"] == canonical_pr_url(retained_url))
        ):
            interrupted.append(True)
            if gate_phase in {
                "damaged_state",
                "legacy_partial",
                "legacy_normalization",
                "normalization_version",
            }:
                lease = kwargs["lease"]
                saved = store.acquire_lease(lease.name, lease.holder, 60)
                assert saved is not None
                state = {"v": 2}
                if gate_phase == "legacy_partial":
                    state = {**saved, "pr_after": "a" * 32}
                    state.pop("active_session", None)
                elif gate_phase == "legacy_normalization":
                    state = dict(saved)
                    state.pop("normalization", None)
                elif gate_phase == "normalization_version":
                    state = dict(saved)
                    with monkeypatch.context() as old_rules:
                        old_rules.setattr(pr_metrics_build, "NORMALIZATION_VERSION", 2)
                        state["normalization"] = pr_metrics_build._normalization_fingerprint()
                assert store.acquire_lease(lease.name, lease.holder, 60, state=state) == state
            raise BetaRateLimitError(
                "Interrupted step after committed mutation", retry_after_seconds=1
            )
        return result

    with monkeypatch.context() as patch:
        patch.setattr(target, method, interrupt)
        with recorded_statements(engines=[store._engine]) as statements:
            with pytest.raises(BetaStoreError, match=r"Factory is off|Interrupted step"):
                refresh(runtime, entity)
        if closed_at:
            assert not any("beta_factory_" in sql for sql in statements[closed_at[0] :])
            runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
            assert _project(runtime, project) is not None
            assert (
                store.acquire_lease(pr_metrics._writer_name(project), "other-writer", 60) is None
            )
            clock.now += 61
    assert interrupted == [True]
    marker = store.get_doc(project, "merged_prs_refresh", "refresh")
    assert (
        marker is not None
        and marker.payload["complete"] is True
        and marker.payload.get("building", False) is (gate_phase != "initial_checkpoint")
    )
    assert marker.payload["generation"] == marker_before.payload["generation"]
    assert len(snapshot_page(store, project).items) == 2
    if intermediate:
        abandoned = marker.payload["building_generation"]
        served_rows = snapshot_page(store, project).items
        with pytest.raises(BetaStoreError, match=r"staged PR|building PR|completed PR"):
            refresh(runtime, entity)
        refused = store.get_doc(project, "merged_prs_refresh", "refresh")
        assert refused.payload["generation"] == marker_before.payload["generation"]
        assert refused.payload["building"] is False
        assert refused.payload["building_generation"] is None
        assert {"generation": abandoned, "rows": True} in refused.payload["cleanup"]
        assert snapshot_page(store, project).items == served_rows
        # An unsupported staged URL must never reach attribution before abandonment.
        if gate_phase.startswith("staging_"):
            assert not store.list_docs(project, "merged_prs", prefix=abandoned + ":").raw_keys
    if gate_phase == "after_staging":
        staged = store.list_docs(project, "merged_prs_staging").items
        assert len(staged) == 1 and staged[0].payload["url"] == canonical_pr_url(retained_url)
    completed = refresh(runtime, entity)
    assert completed["count"] == 1 + len(extra_urls) and completed["skipped_invalid_urls"] == 1
    if (
        gate_phase
        in {"damaged_state", "legacy_partial", "legacy_normalization", "normalization_version"}
        or provider_change
        or intermediate
    ):
        abandoned = marker.payload["building_generation"]
        assert all(
            not key.startswith((abandoned + ":").encode()) for key in _docs(db_uri, project, 103)
        )
    rows = snapshot_page(store, project).items
    assert {doc.payload["item"]["url"] for doc in rows} == {
        canonical_pr_url(retained_url),
        *extra_urls,
    }
    assert all(doc.payload["item"]["ticket_ids"] == [retained_ticket] for doc in rows)
    assert all(doc.payload["item"]["ticket_count"] == 1 for doc in rows)
    assert store.list_docs(project, "merged_prs_staging").raw_keys == ()
    if gate_phase == "legacy_partial":
        head = store.get_doc(project, "merged_prs_refresh", "refresh")
        legacy = {key: value for key, value in head.payload.items() if key != "generation"}
        store.put_doc(project, "merged_prs_refresh", "refresh", legacy)
        rebuilt = refresh(runtime, entity)
        assert rebuilt["complete"] is True and rebuilt["generation"]
        assert [doc.payload["item"] for doc in snapshot_page(store, project).items] == [
            doc.payload["item"] for doc in rows
        ]


def test_refresh_refuses_unreadable_session_sources_without_deleting_cached_prs(
    runtime: FactoryRuntime, project: str, db_uri: str
) -> None:
    session = _session(runtime, project)
    conversations = runtime.conversation_store
    assert conversations is not None
    unsynced = conversations.create_conversation(conversation_id=uuid.uuid4().hex)
    conversations.set_conversation_project(unsynced.id, project)
    prs = SessionPullRequestStore(conversations.storage_location)
    assert prs.read_many([unsynced.id])[unsynced.id].synced is False
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["count"] == 1
    cached = snapshot_page(runtime.beta, project).items
    scope = (SqlConversationMetadata.workspace_id == 0, SqlConversationMetadata.id == session)
    with get_or_create_engine(db_uri).begin() as connection:
        original = connection.scalar(
            sa.select(SqlConversationMetadata.pull_requests).where(*scope)
        )
        assert isinstance(original, str)
        connection.execute(
            sa.update(SqlConversationMetadata).where(*scope).values(pull_requests='{"prs":"bad"}')
        )
    try:
        with pytest.raises(BetaStoreError, match="source"):
            refresh(runtime, entity)
        assert snapshot_page(runtime.beta, project).items == cached
        marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
        assert (
            marker is not None
            and marker.payload["complete"] is True
            and marker.payload["building"] is True
        )
    finally:
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlConversationMetadata).where(*scope).values(pull_requests=original)
            )
    assert refresh(runtime, entity)["complete"] is True
    assert [doc.payload for doc in snapshot_page(runtime.beta, project).items] == [
        doc.payload for doc in cached
    ]
    assert all(runtime.beta.get_doc(project, "merged_prs", doc.key) == doc for doc in cached)


@pytest.mark.parametrize(
    "change",
    [
        "reorder",
        "remove",
        "unfile-session",
        "delete-session",
        "add-before",
        "add-after",
        "add-pr-before",
        "add-pr-after",
    ],
)
def test_refresh_keeps_session_prs_when_membership_changes_between_steps(
    runtime: FactoryRuntime, project: str, change: str
) -> None:
    session = _session(runtime, project)
    entity = _project(runtime, project)
    assert runtime.conversation_store is not None
    following = None
    if change in {"unfile-session", "delete-session", "add-before", "add-after"}:
        session, following = sorted([session, _session(runtime, project)])
        if change == "add-before":
            session, following = following, session
        if change.startswith("add-"):
            assert runtime.conversation_store.set_conversation_project(following, None)
    prs = SessionPullRequestStore(runtime.conversation_store.storage_location)
    urls = [URL, *[URL + str(index) for index in range(100, 116)]]
    reports = parse_reports(
        [
            {
                "url": url,
                "provider": "github",
                "host": "example.com",
                "repository": "team/repo",
                "number": int(url.rsplit("/", 1)[1]),
                "relationship": "created",
                "first_seen_at": 1,
                "last_seen_at": index + 2,
            }
            for index, url in enumerate(urls)
        ]
    )
    prs.apply_report(
        session,
        reports,
        fetched=[FetchedState(report.url, report.number, "MERGED", False) for report in reports],
        requested_at=20,
    )
    for _ in range(10):
        progress = pr_metrics.refresh(runtime, entity)
        rows = runtime.beta.list_docs(
            project, "merged_prs", prefix=progress["building_generation"] + ":"
        ).items
        if len(rows) == 16:
            break
    else:
        pytest.fail("The first session batch was not checkpointed")
    visited = {row.payload["item"]["url"] for row in rows}
    missing = (set(urls) - visited).pop()
    expected = set(urls)
    if change == "reorder":
        report = next(report for report in reports if report.url == missing)
        updated = prs.apply_report(session, [replace(report, last_seen_at=1_000)])
        assert updated is not None and updated.entries[0].url == missing
    elif change == "remove":
        assert prs.remove(session, min(visited))
    elif change in {"add-pr-before", "add-pr-after"}:
        cutoff = max(pr_key(url) for url in visited)
        candidates = [URL + str(index) for index in range(200, 400)]
        new_url = (min if change == "add-pr-before" else max)(candidates, key=pr_key)
        assert (pr_key(new_url) < cutoff) is (change == "add-pr-before")
        report = replace(reports[0], url=new_url, number=int(new_url.rsplit("/", 1)[1]))
        prs.apply_report(
            session,
            [report],
            fetched=[FetchedState(new_url, report.number, "MERGED", False)],
            requested_at=20,
        )
        if change == "add-pr-after":
            expected.add(new_url)
    else:
        assert following is not None
        cutoff = max(pr_key(url) for url in visited)
        candidates = [URL + str(index) for index in range(200, 400)]
        following_urls = [min(candidates, key=pr_key), max(candidates, key=pr_key)]
        assert pr_key(following_urls[0]) < cutoff < pr_key(following_urls[1])
        assert prs.remove(following, URL)
        following_reports = [
            replace(reports[0], url=url, number=int(url.rsplit("/", 1)[1]))
            for url in following_urls
        ]
        prs.apply_report(
            following,
            following_reports,
            fetched=[
                FetchedState(report.url, report.number, "MERGED", False)
                for report in following_reports
            ],
            requested_at=20,
        )
        if change == "unfile-session":
            assert runtime.conversation_store.set_conversation_project(session, None)
        elif change == "delete-session":
            assert asyncio.run(runtime.conversation_store.delete_conversation(session))
        else:
            assert runtime.conversation_store.set_conversation_project(following, project)
        progress = pr_metrics.refresh(runtime, entity)
        if change in {"unfile-session", "delete-session"}:
            expected = visited | set(following_urls)
        elif change == "add-after":
            expected |= set(following_urls)
    completed = refresh(runtime, entity)
    actual = {row.payload["item"]["url"] for row in snapshot_page(runtime.beta, project).items}
    assert actual == expected
    assert completed["complete"] is True and completed["count"] == len(expected)
    if following is not None:
        assert progress["progress"]["sources_read"] == (1 if change == "add-before" else 2)


@pytest.mark.parametrize(
    ("source", "invalid"),
    [
        pytest.param("session", "https://#x", id="session-malformed"),
        pytest.param("ticket", "https://#x", id="ticket-malformed"),
        pytest.param(
            "session", "https://code.example.com/" + "\U0001f600" * 2_010 + "/pull/1", id="unicode"
        ),
        pytest.param(
            "session", "https://code.example.com/" + "\x01" * 2_010 + "/pull/1", id="control"
        ),
    ],
)
def test_refresh_skips_invalid_source_urls_accepted_by_host_reports(
    runtime: FactoryRuntime, project: str, source: str, invalid: str
) -> None:
    session = _session(runtime, project)
    ticket = _ticket(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["count"] == 1
    genuine = snapshot_page(runtime.beta, project).items
    reports = parse_reports(
        [
            {
                "url": invalid,
                "provider": "github",
                "host": "example.com",
                "repository": "team/repo",
                "number": 8,
                "relationship": "created",
                "first_seen_at": 1,
                "last_seen_at": 2,
            }
        ]
    )
    assert len(reports) == 1 and reports[0].url == invalid
    if source == "session":
        conversations = runtime.conversation_store
        assert conversations is not None
        invalid_session = conversations.create_conversation(project_id=project)
        SessionPullRequestStore(conversations.storage_location).apply_report(
            invalid_session.id,
            reports,
            fetched=FetchedState(invalid, 8, "MERGED", False),
            requested_at=20,
        )
    else:
        invalid_ticket = _ticket(runtime, project, None)
        runtime.tickets.append_event(
            project,
            invalid_ticket,
            kind="output",
            actor=EventActor(),
            payload={"type": "pull_request", "url": invalid},
        )
    result = refresh(runtime, entity)
    assert result["complete"] is True and result["count"] == 1
    assert result["skipped_invalid_urls"] == 1
    docs = snapshot_page(runtime.beta, project).items
    assert [doc.payload for doc in docs] == [doc.payload for doc in genuine]
    assert all(runtime.beta.get_doc(project, "merged_prs", doc.key) == doc for doc in genuine)
    assert len(docs) == 1 and docs[0].key.endswith(":" + pr_key(URL))
    assert docs[0].payload["item"]["session_id"] == session
    assert docs[0].payload["item"]["ticket_ids"] == [ticket]
    assert docs[0].payload["item"]["ticket_count"] == 1
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload == result
    assert pr_metrics._refresh_status(marker) == {
        key: value
        for key, value in result.items()
        if key not in {"cleanup", "building_generation"}
    }


def test_rate_refusal_leaves_an_incomplete_marker_and_retry_skips_finished_writes(
    runtime: FactoryRuntime, project: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = kinds.DOC_KINDS["merged_prs"]
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs", replace(original, burst=1))
    for number in (7, 8):
        _ticket(runtime, project, f"https://example.com/team/repo/pull/{number}")
    entity = _project(runtime, project)
    with pytest.raises(BetaRateLimitError):
        refresh(runtime, entity)
    assert (
        runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload["complete"] is False
    )
    clock.now += 1
    assert refresh(runtime, entity)["count"] == 2
    assert len(snapshot_page(runtime.beta, project).items) == 2


def test_source_bounds_refuse_instead_of_publishing_partial_counts(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = {_session(runtime, project, URL + str(index)) for index in range(5)}
    monkeypatch.setattr(pr_metrics, "SOURCE_MAX", 6)
    monkeypatch.setattr(pr_metrics, "SESSION_PAGE_MAX", 2)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["count"] == 5
    cached = snapshot_page(runtime.beta, project).items
    assert len(cached) == 5 and {doc.payload["item"]["session_id"] for doc in cached} == sources

    monkeypatch.setattr(pr_metrics, "SOURCE_MAX", 3)
    with recorded_statements(db_uri) as statements:
        with pytest.raises(BetaCapError, match="sessions"):
            refresh(runtime, entity)
    assert (
        sum(
            statement.startswith("SELECT omnigent_conversation_metadata.id ")
            for statement in statements
        )
        == 2
    )
    assert snapshot_page(runtime.beta, project).items == cached
    assert (
        runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload["complete"] is True
    )

    conversations = runtime.conversation_store
    assert conversations is not None
    for session_id in sorted(sources)[2:]:
        conversations.set_conversation_project(session_id, None)
    monkeypatch.setattr(pr_metrics, "SOURCE_MAX", 2)
    first = _ticket(runtime, project)
    second = _ticket(runtime, project)
    assert set(refreshed_items(runtime, project)[pr_key(URL)]["ticket_ids"]) == {
        first,
        second,
    }
    _ticket(runtime, project)
    with pytest.raises(BetaCapError, match="tickets"):
        refresh(runtime, _project(runtime, project))
    assert (
        runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload["complete"] is True
    )


@pytest.mark.parametrize("exhausted", ["output", "events"])
def test_build_budget_refuses_before_replacing_served_generation(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, exhausted: str
) -> None:
    first = _ticket(runtime, project) if exhausted == "events" else _session(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["count"] == 1
    cached = snapshot_page(runtime.beta, project).items
    second = _ticket(runtime, project, URL + "8")
    if exhausted == "output":
        from omnigent.factory.beta import pr_metrics_build

        spec = kinds.DOC_KINDS["merged_prs"]
        monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs", replace(spec, cap=2))
        monkeypatch.setattr(pr_metrics_build, "URL_MAX", 1)
        message = "merged_prs"
    else:
        counts = [
            len(runtime.tickets.list_events(project, ticket).items) for ticket in (first, second)
        ]
        budget = max(counts)
        assert all(count <= budget for count in counts) and sum(counts) > budget
        monkeypatch.setattr(pr_metrics, "EVENT_MAX", budget)
        message = "events"
    with pytest.raises(BetaCapError, match=message):
        refresh(runtime, entity)
    assert snapshot_page(runtime.beta, project).items == cached
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert (
        marker is not None
        and marker.payload["complete"] is True
        and marker.payload["building"] is False
    )


def test_refresh_accepts_many_tickets_for_one_pr(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    session = _session(runtime, project)
    # Exceed the attribution sample, retaining equal timestamps and its ordering boundary.
    ticket_total = 2 * pr_metrics.TICKET_SAMPLE_MAX + 1
    moved: dict[str, int] = {}
    for index in range(ticket_total):
        timestamp = (ticket_total - index) // 2
        with monkeypatch.context() as ticket_clock:
            ticket_clock.setattr(ticket_store, "now_epoch", lambda timestamp=timestamp: timestamp)
            ticket = runtime.tickets.create_ticket(
                project,
                title="Shared change",
                description="",
                stage_id="done",
                actor=EventActor(),
                events=[
                    ("output", {"type": "pull_request", "url": URL}),
                    ("updated", {"changes": {"stage_id": "done"}}),
                ],
            )
        moved[ticket.id] = timestamp
    ticket_ids = sorted(moved)
    pages: list[str] = []
    source_work = 0
    work_per_step: list[int] = []
    real_tickets = runtime.tickets.list_tickets
    real_events = runtime.tickets.list_events

    def list_tickets(*args: Any, **kwargs: Any) -> Any:
        nonlocal source_work
        source_work += 1
        clock.now += 1
        page = real_tickets(*args, **kwargs)
        pages.extend(ticket.id for ticket in page.items)
        return page

    def list_events(*args: Any, **kwargs: Any) -> Any:
        nonlocal source_work
        page = real_events(*args, **kwargs)
        source_work += max(1, len(page.items))
        return page

    list_docs = runtime.beta.list_docs

    def staging_page(*args: Any, **kwargs: Any) -> Any:
        nonlocal source_work
        page = list_docs(*args, **kwargs)
        if args[1] == "merged_prs_staging" and kwargs.get("prefix", "").count(":") == 2:
            source_work += max(1, len(page.raw_keys))
        return page

    one_step = pr_metrics.refresh
    engines = [
        runtime.beta._engine,
        get_or_create_engine(runtime.conversation_store.storage_location),
    ]

    calls = 0

    def bounded_step(factory: Any, entity: Any) -> Any:
        nonlocal calls, source_work
        calls += 1
        source_work = 0
        with recorded_build_budget(engines) as budget:
            result = one_step(factory, entity)
        assert budget["reads"] <= 600 and budget["writes"] <= 200 and budget["deletes"] <= 200
        assert source_work <= pr_metrics_build.BATCH
        work_per_step.append(source_work)
        return result

    monkeypatch.setattr(runtime.beta, "list_docs", staging_page)
    monkeypatch.setattr(pr_metrics, "refresh", bounded_step)
    monkeypatch.setattr(runtime.tickets, "list_tickets", list_tickets)
    monkeypatch.setattr(runtime.tickets, "list_events", list_events)
    assert refresh(runtime, _project(runtime, project))["complete"] is True
    docs = snapshot_page(runtime.beta, project).items
    assert len(docs) == 1 and docs[0].key.endswith(":" + pr_key(URL))
    payload = docs[0].payload["item"]
    assert payload["url"] == URL and payload["session_id"] == session
    assert payload["merged_at"] == min(moved.values())
    assert payload["ticket_count"] == ticket_total
    assert (
        payload["ticket_ids"]
        == sorted(ticket_ids, key=lambda ticket: (moved[ticket], ticket))[:20]
    )
    assert pages == sorted(ticket_ids, key=lambda ticket: (moved[ticket], ticket), reverse=True)
    assert calls < ticket_total  # Multiple short ticket phases share a bounded request.
    assert max(work_per_step) == pr_metrics_build.BATCH


def test_refresh_checks_every_payload_before_deleting_stale_rows(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.beta.pr_metrics_build import Builder

    _session(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["complete"] is True
    previous = snapshot_page(runtime.beta, project).items
    rng = random.Random(6)
    oversized_url = "https://example.com/" + "".join(
        rng.choices(string.ascii_letters + string.digits, k=pr_metrics.MERGED_PR_PAYLOAD_MAX_BYTES)
    )
    _session(runtime, project, URL + "8")
    normalize = Builder.url
    with monkeypatch.context() as patch:
        patch.setattr(
            Builder,
            "url",
            lambda self, value: oversized_url if value == URL + "8" else normalize(self, value),
        )
        with pytest.raises(BetaValueTooLargeError):
            refresh(runtime, entity)
    assert snapshot_page(runtime.beta, project).items == previous

    class OversizeCipher(_XorCipher):
        def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
            metadata, ciphertext = super().encrypt(plaintext)
            payload = json.loads(compression.decode(plaintext) or "{}")
            if payload.get("item", payload).get("url") == URL + "8":
                ciphertext += b"x" * BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
            return metadata, ciphertext

    monkeypatch.setitem(envelope._ciphers, "factory", OversizeCipher())
    with pytest.raises(BetaValueTooLargeError, match="envelope"):
        refresh(runtime, entity)
    assert snapshot_page(runtime.beta, project).items == previous
    monkeypatch.setitem(envelope._ciphers, "factory", _XorCipher())
    recovered = refresh(runtime, entity)
    assert recovered["complete"] is True and recovered["count"] == 2
    assert recovered["generation"] != previous[0].key.split(":", 1)[0]
    assert {doc.payload["item"]["url"] for doc in snapshot_page(runtime.beta, project).items} == {
        URL,
        URL + "8",
    }


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_maximum_merged_pr_payload_leaves_envelope_headroom(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    if encrypted:
        monkeypatch.setitem(envelope._ciphers, "factory", _XorCipher())
    rng = random.Random(7)
    payload = {
        "v": 1,
        "url": "https://example.com/",
        "merged_at": 2**63 - 1,
        "session_id": uuid.UUID(int=rng.getrandbits(128)).hex,
        "ticket_ids": [uuid.UUID(int=rng.getrandbits(128)).hex for _ in range(20)],
        "ticket_count": pr_metrics.SOURCE_MAX,
    }
    remaining = pr_metrics.MERGED_PR_PAYLOAD_MAX_BYTES - len(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    )
    payload["url"] += "".join(rng.choices(string.ascii_letters + string.digits, k=remaining))
    assert (
        len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
        == pr_metrics.MERGED_PR_PAYLOAD_MAX_BYTES
    )
    pr_metrics.MergedPr.model_validate(payload)
    pr_metrics._check_payload(payload)
    position = payload["session_id"] + ":" + "f" * 32
    row = {
        "v": 1,
        "item": payload,
        "claim": [-2, float(2**63 - 1), payload["session_id"]],
        "sample": [[2**63 - 1, ticket] for ticket in payload["ticket_ids"]],
        "applied_through": {
            "sessions": position,
            "tickets": [2**63 - 1, payload["ticket_ids"][-1]],
        },
        "created_by": "s:" + position,
    }
    [sealed] = envelope.seal_envelopes(
        0, [row], max_stored_bytes=BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES, domain="factory"
    )
    assert len(sealed) < BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES - 4_096
    assert runtime.beta.put_doc(
        project, "merged_prs", "0" * 32 + ":" + pr_key(payload["url"]), row
    )
    assert (
        runtime.beta.get_doc(
            project, "merged_prs", "0" * 32 + ":" + pr_key(payload["url"])
        ).payload
        == row
    )


@pytest.mark.parametrize("interruption", ["rate", "gate", "deadline"])
def test_record_keeps_existing_counts_and_validates_the_whole_batch(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    interruption: str,
) -> None:
    get_docs, put_doc = runtime.beta.get_docs, runtime.beta.put_doc
    monkeypatch.setattr(runtime.beta, "_gate", runtime.beta_open)
    read_keys: list[list[str]] = []

    def read_batch(project_id: str, kind: str, keys: list[str]) -> Any:
        read_keys.append(keys)
        return get_docs(project_id, kind, keys)

    second = {**COUNTS, "sha": "d" * 40}
    batch = {"stats": [COUNTS, {**COUNTS, "added": 4}, second]}
    attempted: list[str] = []
    closed_at: list[int] = []

    def refuse_second(*args: Any, **kwargs: Any) -> bool:
        attempted.append(args[2])
        assert kwargs["insert_only"] is True
        assert kwargs["lease"].name == pr_metrics._writer_name(project)
        if args[2] == second["sha"]:
            if interruption == "gate":
                runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
                assert _project(runtime, project) is not None and not runtime.beta_open(project)
                closed_at.append(len(statements))
                return put_doc(*args, **kwargs)
            raise BetaRateLimitError("second record refused", retry_after_seconds=5)
        result = put_doc(*args, **kwargs)
        if interruption == "deadline":
            clock.now += 60
        return result

    with monkeypatch.context() as patch:
        patch.setattr(runtime.beta, "get_docs", read_batch)
        patch.setattr(runtime.beta, "put_doc", refuse_second)
        if interruption == "deadline":
            patch.setattr(pr_metrics, "time", SimpleNamespace(monotonic=clock))
        with recorded_statements(engines=[runtime.beta._engine]) as statements:
            refusal = {
                "rate": "second record refused",
                "gate": "Factory is off",
                "deadline": "ran out of time",
            }[interruption]
            with pytest.raises(BetaStoreError, match=refusal):
                record(runtime, project, batch)
    if closed_at:
        assert not any("beta_factory_" in sql for sql in statements[closed_at[0] :])
        runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
        assert _project(runtime, project) is not None
        assert (
            runtime.beta.acquire_lease(pr_metrics._writer_name(project), "other-writer", 65)
            is None
        )
        clock.now += 66
    assert attempted == ([SHA] if interruption == "deadline" else [SHA, second["sha"]])
    assert runtime.beta.get_doc(project, "line_stats", SHA).payload["added"] == 3
    assert runtime.beta.get_doc(project, "line_stats", second["sha"]) is None
    assert record(runtime, project, batch) == 1
    assert runtime.beta.get_doc(project, "line_stats", second["sha"]).payload == {
        "v": 1,
        **{key: value for key, value in second.items() if key != "sha"},
    }
    assert read_keys == [[SHA, second["sha"]]]
    reads = [
        sql for sql in statements if "FROM beta_factory_docs" in sql and "doc_key IN (" in sql
    ]
    assert len(reads) == 1
    assert "workspace_id =" in reads[0] and "project_id =" in reads[0]
    assert "kind =" in reads[0] and "LIMIT" in reads[0]
    with monkeypatch.context() as patch:
        patch.setattr(runtime.beta, "get_docs", lambda *_args, **_kwargs: {})
        assert record(runtime, project, {"stats": [{**COUNTS, "added": 4}]}) == 0
    assert runtime.beta.get_doc(project, "line_stats", SHA).payload["added"] == 3


def test_record_caps_and_replays_a_full_batch(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
) -> None:
    original = kinds.DOC_KINDS["line_stats"]
    assert original.cap == 5_000
    monkeypatch.setitem(kinds.DOC_KINDS, "line_stats", replace(original, cap=2))
    assert record(runtime, project, {"stats": [COUNTS, {**COUNTS, "sha": "d" * 40}]}) == 2
    before = runtime.beta.list_docs(project, "line_stats").items
    with pytest.raises(BetaStoreError):
        record(
            runtime, project, {"stats": [{**COUNTS, "sha": "b" * 40}, {**COUNTS, "sha": "bad"}]}
        )
    assert runtime.beta.get_doc(project, "line_stats", "b" * 40) is None
    assert runtime.beta.list_docs(project, "line_stats").items == before
    counters = _docs(db_uri, project, kinds.COUNTER_KIND_CODE)
    assert len(counters) == 2
    assert all(payload == {"v": 1, "n": 2} for payload, _expires in counters.values())
    with pytest.raises(BetaCapError, match="line_stats"):
        record(runtime, project, {"stats": [{**COUNTS, "sha": "b" * 40}]})
    assert runtime.beta.list_docs(project, "line_stats").items == before
    assert _docs(db_uri, project, kinds.COUNTER_KIND_CODE) == counters

    monkeypatch.setitem(kinds.DOC_KINDS, "line_stats", original)
    accepted = {"stats": [{**COUNTS, "sha": f"{index:040x}"} for index in range(100, 150)]}
    keys = [row["sha"] for row in accepted["stats"]]
    clock.now += original.burst / original.writes_per_second
    with pytest.raises(BetaRateLimitError, match="too many line_stats") as refused:
        record(runtime, project, accepted)
    prefix = runtime.beta.get_docs(project, "line_stats", keys)
    assert set(prefix) == set(keys[: original.burst])
    assert refused.value.retry_after_seconds == 1
    with pytest.raises(BetaRateLimitError, match="too many line_stats"):
        record(runtime, project, accepted)
    assert runtime.beta.get_docs(project, "line_stats", keys) == prefix
    clock.now += refused.value.retry_after_seconds
    attempted: list[str] = []
    put_doc = runtime.beta.put_doc

    def refuse_within_full_batch(*args: Any, **kwargs: Any) -> bool:
        clock.now += 1
        attempted.append(args[2])
        if len(attempted) == 26:
            raise BetaRateLimitError("full batch interrupted", retry_after_seconds=1)
        return put_doc(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.beta, "put_doc", refuse_within_full_batch)
        with pytest.raises(BetaRateLimitError, match="full batch interrupted"):
            record(runtime, project, accepted)
        assert len(runtime.beta.get_docs(project, "line_stats", keys)) == original.burst + 25
        # Replay the same accepted 50-record request, including its committed prefix.
        assert record(runtime, project, accepted) == 5
        assert record(runtime, project, accepted) == 0
    assert len(attempted) == 31
    stored = runtime.beta.get_docs(project, "line_stats", keys)
    assert len(stored) == 50
    assert all(row.payload["added"] == COUNTS["added"] for row in stored.values())


@pytest.mark.parametrize(
    "arguments",
    [
        {"stats": [{**COUNTS, "sha": "a" * 39}]},
        {"stats": [{**COUNTS, "sha": "A" * 40}]},
        {"stats": [{**COUNTS, "sha": "g" * 40}]},
        {"stats": [{**COUNTS, "added": -1}]},
        {"stats": [{**COUNTS, "files": True}]},
        {"stats": [{**COUNTS, "removed": "1"}]},
        {"stats": [{**COUNTS, "raw_added": 1}]},
        {"stats": [{**COUNTS, "raw_removed": 0}]},
        {"stats": [{**COUNTS, "files": 2**63}]},
        {"stats": [{**COUNTS, "unknown": 1}]},
        pytest.param({"stats": []}, id="empty-batch"),
        pytest.param({"stats": [COUNTS] * 51}, id="oversized-batch"),
    ],
)
def test_line_stats_reject_invalid_shas_counts_and_fields(
    arguments: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        RecordLineStats.model_validate(arguments)


@pytest.mark.parametrize("count", [0, 2**63 - 1])
def test_line_stats_accept_inclusive_count_endpoints(count: int) -> None:
    counts = dict.fromkeys(("added", "removed", "raw_added", "raw_removed", "files"), count)
    arguments = {"stats": [{"sha": SHA, **counts}]}
    assert RecordLineStats.model_validate(arguments).model_dump() == arguments


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"v": 2}, pr_key(URL)),
        pytest.param({"outer_v": 2}, pr_key(URL), id="unsupported-outer-version"),
        pytest.param({"session_id": "not-a-uuid"}, pr_key(URL), id="invalid-session-id"),
        pytest.param(
            {"ticket_ids": ["not-a-uuid"], "ticket_count": 1},
            pr_key(URL),
            id="invalid-ticket-id",
        ),
        pytest.param(
            {"ticket_ids": ["b" * 32], "ticket_count": 0},
            pr_key(URL),
            id="sample-exceeds-count",
        ),
        pytest.param({"ticket_count": True}, pr_key(URL), id="boolean-ticket-count"),
        pytest.param({"ticket_count": -1}, pr_key(URL), id="negative-ticket-count"),
        pytest.param({}, "0" * 32, id="canonical-url-wrong-key"),
        pytest.param({}, "bad:" + pr_key(URL), id="invalid-generation-prefix"),
        pytest.param({}, "a" * 32 + ":extra:" + pr_key(URL), id="extra-generation-segment"),
        pytest.param({"url": URL + "/files"}, pr_key(URL), id="noncanonical-url-canonical-key"),
        pytest.param(
            {"url": URL.rsplit("/", 1)[0] + "/03"},
            pr_key(URL.rsplit("/", 1)[0] + "/3"),
            id="noncanonical-pr-number",
        ),
        pytest.param(None, pr_key(URL), id="supported-version-missing-fields"),
    ],
)
def test_merged_pr_reader_rejects_invalid_payloads(
    change: dict[str, Any] | None, key: str
) -> None:
    payload = {
        "v": 1,
        "url": URL,
        "merged_at": None,
        "session_id": None,
        "ticket_ids": [],
        "ticket_count": 0,
    }
    if change is None:
        payload = {"v": 1, "merged_at": None}
    else:
        if "outer_v" in change:
            payload = {"v": change["outer_v"], "item": payload}
        else:
            payload.update(change)
    doc = Doc(
        project_id="a" * 32,
        kind="merged_prs",
        key=key,
        payload=payload,
        updated_at=1,
        expires_day=None,
    )
    assert pr_metrics._merged_pr(doc) is None


@pytest.mark.parametrize(
    "change",
    [
        {"after": "bad"},
        {"after": ("a" * 32 + ":" + "d" * 32).encode().hex()},
        {"v": 2},
        {"unexpected": 1},
        {"generation": None},
        {"limit": True},
        {"limit": 0},
        {"nonce": "bad"},
        {"prev_nonce": "a" * 32},
        {"written_at": -1},
    ],
)
def test_merged_pr_cursor_rejects_invalid_shapes(change: dict[str, Any]) -> None:
    payload = {
        "v": 1,
        "endpoint": "merged-prs",
        "project": "a" * 32,
        "generation": "b" * 32,
        "limit": 1,
        "nonce": "c" * 32,
        "after": ("b" * 32 + ":" + "d" * 32).encode().hex(),
        "prev_nonce": None,
        "prev_after": None,
        "written_at": 1,
        **change,
    }
    if payload["generation"] is None:
        del payload["generation"]
    with pytest.raises(ValidationError):
        pr_metrics._MergedPrCursor.model_validate(payload)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "m2.4." + "a" * 32,
        "m2.20000.0." + "A" * 32,
        "m2.20000.0." + "a" * 31,
        "m2.20000.0." + "a" * 32 + "\n",
    ],
)
def test_merged_pr_token_rejects_invalid_shapes(token: str) -> None:
    with pytest.raises(BetaStoreError):
        pr_metrics._parse_cursor(token)


@pytest.mark.parametrize("change", [{"sha": SHA}, {"v": 2}, {"added": "3"}])
def test_line_stats_reader_rejects_a_payload_sha(change: dict[str, Any]) -> None:
    doc = Doc(
        project_id="a" * 32,
        kind="line_stats",
        key=SHA,
        payload={
            "v": 1,
            **{key: value for key, value in COUNTS.items() if key != "sha"},
            **change,
        },
        updated_at=1,
        expires_day=None,
    )
    assert pr_metrics._line_stats(doc) is None


@pytest.mark.parametrize(
    "change",
    [
        {"v": 2},
        {"count": "bad"},
        {"complete": "yes"},
        {"refreshed_at": float("nan")},
        pytest.param({"refreshed_at": None, "count": None}, id="missing-completion-metadata"),
    ],
)
def test_refresh_status_reader_rejects_invalid_payloads(change: dict[str, Any]) -> None:
    doc = Doc(
        project_id="a" * 32,
        kind="merged_prs_refresh",
        key="refresh",
        payload={
            key: value
            for key, value in {
                "v": 1,
                "complete": True,
                "refreshed_at": 1,
                "count": 0,
                **change,
            }.items()
            if value is not None
        },
        updated_at=1,
        expires_day=None,
    )
    assert pr_metrics._refresh_status(doc) is None


def test_another_writer_is_refused_and_the_lease_is_removed_after_a_write(
    runtime: FactoryRuntime, project: str, db_uri: str
) -> None:
    name = pr_metrics._writer_name(project)
    assert runtime.beta.acquire_lease(name, "other-server", 300) == {}
    with pytest.raises(pr_metrics.BetaRevisionConflictError, match="already running"):
        refresh(runtime, _project(runtime, project))
    with pytest.raises(BetaRateLimitError, match="already running"):
        record(runtime, project, {"stats": [COUNTS]})
    runtime.beta.release_lease(name, "other-server", completed=True)
    assert refresh(runtime, _project(runtime, project))["complete"]
    assert runtime.beta.acquire_lease(name, "next-server", 300) == {}
    runtime.beta.release_lease(name, "next-server", completed=True)

    from omnigent.factory.beta.pr_metrics_build import Builder, BuildState

    entity = _project(runtime, project)
    pending = pr_metrics.refresh(runtime, entity)
    assert pending["building"] is True and pending["complete"] is False
    saved = runtime.beta.acquire_lease(name, "before-report", 60)
    state_before_report = BuildState.model_validate(saved)
    assert state_before_report.generation == pending["building_generation"]
    runtime.beta.release_lease(name, "before-report")
    assert record(runtime, project, {"stats": [{**COUNTS, "sha": "b" * 40}]}) == 1
    assert runtime.beta.acquire_lease(name, "after-report", 60) == saved
    runtime.beta.release_lease(name, "after-report")
    resumed = pr_metrics.refresh(runtime, entity)
    assert resumed["building_generation"] == state_before_report.generation
    assert refresh(runtime, entity)["generation"] == state_before_report.generation

    head = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload
    assert runtime.beta.acquire_lease(name, "head-guard", 60) == {}
    state = BuildState(
        generation="0" * 32,
        served_at_start="f" * 32,
        started_at=0,
        done_stages=["done"],
        phase="switch",
    )
    with pytest.raises(pr_metrics.BetaRevisionConflictError, match="generation changed"):
        Builder(
            runtime,
            _project(runtime, project),
            pr_metrics.WorkerLease(name, "head-guard"),
            state,
            head,
        ).switch()
    assert runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload == head
    runtime.beta.release_lease(name, "head-guard", completed=True)
    runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
    assert _project(runtime, project) is not None and not runtime.beta_open(project)
    with workspace_scope(7):
        SqlAlchemyProjectStore(db_uri).create(project, "PR board", None)
        runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
        with pr_metrics._writer(runtime, project) as (_check, lease):
            assert runtime.beta.put_doc(project, "line_stats", SHA, {"v": 1}, lease=lease)
        scoped_name = pr_metrics._writer_name(project)
        assert runtime.beta.acquire_lease(scoped_name, "after-report", 60) == {}
        runtime.beta.release_lease(scoped_name, "after-report", completed=True)
        assert refresh(runtime, _project(runtime, project))["complete"]
        assert runtime.beta.acquire_lease(scoped_name, "after-refresh", 60) == {}
        runtime.beta.release_lease(scoped_name, "after-refresh", completed=True)
    assert runtime.beta.get_doc(project, "line_stats", SHA) is None
    assert runtime.beta.acquire_lease(name, "after-workspace-write", 300) == {}
    runtime.beta.release_lease(name, "after-workspace-write", completed=True)


@pytest.mark.parametrize("boundary", ["gather", "slow-staging", "switch", "published-retry"])
def test_refresh_deadline_refuses_and_releases_its_lease(
    runtime: FactoryRuntime,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    _session(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["complete"] is True
    cached = snapshot_page(runtime.beta, project).items
    ticket = _ticket(runtime, project, URL + "8")
    from omnigent.factory.beta import pr_metrics_build

    monkeypatch.setattr(pr_metrics_build, "time", SimpleNamespace(monotonic=clock))
    if boundary == "slow-staging":
        for _ in range(33):
            runtime.tickets.append_event(
                project,
                ticket,
                kind="output",
                actor=EventActor(),
                payload={"type": "pull_request", "url": URL + "8"},
            )
        put = runtime.beta.put_doc
        staged: list[str] = []

        def slow_staging(project_id: str, kind: str, key: str, *args: Any, **kwargs: Any) -> Any:
            result = put(project_id, kind, key, *args, **kwargs)
            if kind == "merged_prs_staging":
                staged.append(key)
                clock.now += 2
            return result

        monkeypatch.setattr(runtime.beta, "put_doc", slow_staging)
        positions: list[int] = []
        for _ in range(100):
            before = clock.now
            result = pr_metrics.refresh(runtime, entity)
            assert clock.now - before <= 8
            if result["complete"]:
                break
            assert snapshot_page(runtime.beta, project).items == cached
            saved = runtime.beta.acquire_lease(pr_metrics._writer_name(project), "inspect", 60)
            assert saved is not None
            if saved["event_after"] is not None:
                positions.append(int(saved["event_after"].split(":")[0]))
            runtime.beta.release_lease(pr_metrics._writer_name(project), "inspect")
        else:
            pytest.fail("Sustained staging slowness prevented refresh progress")
        assert len(positions) >= 8 and positions == sorted(set(positions))
        assert len(staged) == 34
        items = [doc.payload["item"] for doc in snapshot_page(runtime.beta, project).items]
        assert len(items) == 2
        assert next(item for item in items if item["url"] == URL + "8")["ticket_count"] == 1
        assert not runtime.beta.list_docs(project, "merged_prs_staging").raw_keys
        return
    if boundary in {"switch", "published-retry"}:
        switch = pr_metrics_build.Builder.switch

        def slow_switch(self: Any) -> Any:
            result = switch(self)
            clock.now += 11
            if boundary == "published-retry":
                raise BetaRateLimitError("Stopped after publication", retry_after_seconds=1)
            return result

        monkeypatch.setattr(pr_metrics_build.Builder, "switch", slow_switch)
        published_generation = None
        if boundary == "published-retry":
            with pytest.raises(BetaRateLimitError, match="Stopped after publication"):
                refresh(runtime, entity)
            published_generation = runtime.beta.get_doc(
                project, "merged_prs_refresh", "refresh"
            ).payload["generation"]
        completed = refresh(runtime, entity)
        head = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload
        assert completed["complete"] is True and completed["count"] == 2
        assert completed["generation"] == head["generation"]
        if published_generation is not None:
            assert completed["generation"] == published_generation
        assert head["building"] is False
        return

    gather = pr_metrics_build.Builder.sessions

    def expire(self: Any) -> None:
        gather(self)
        clock.now += 11

    monkeypatch.setattr(pr_metrics_build.Builder, "sessions", expire)
    with pytest.raises(BetaRateLimitError, match="ran out of time"):
        refresh(runtime, entity)
    assert snapshot_page(runtime.beta, project).items == cached
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert (
        marker is not None
        and marker.payload["complete"] is True
        and marker.payload["building"] is True
    )
    name = pr_metrics._writer_name(project)
    resumed = runtime.beta.acquire_lease(name, "after-deadline", 300)
    assert resumed is not None and resumed["generation"] == marker.payload["building_generation"]
    assert resumed["phase"] == "sessions"
    runtime.beta.release_lease(name, "after-deadline", completed=True)


@pytest.mark.parametrize(
    "takeover", ["record", "pending", "delete", "row", "complete", "checkpoint"]
)
def test_expired_writers_are_fenced_at_each_mutation(
    runtime: FactoryRuntime,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    takeover: str,
) -> None:
    entity = _project(runtime, project)
    if takeover == "record":
        original_get = runtime.beta.get_docs
        original_release = runtime.beta.release_lease
        interrupted = False
        successor_running = False
        successor: list[tuple[str, str]] = []
        winner = {**COUNTS, "added": 4}

        def release_lease(name: str, holder: str, *, completed: bool = False) -> None:
            if successor_running:
                # Pause the successor's cleanup while the stale writer resumes.
                successor.append((name, holder))
                return
            original_release(name, holder, completed=completed)

        def get_docs(*args: Any, **kwargs: Any) -> Any:
            nonlocal interrupted, successor_running
            found = original_get(*args, **kwargs)
            if args[1:] == ("line_stats", [SHA]) and not interrupted:
                interrupted = True
                clock.now += 64
                assert (
                    runtime.beta.acquire_lease(pr_metrics._writer_name(project), "contender", 65)
                    is None
                )
                clock.now += 1
                successor_running = True
                assert record(runtime, project, {"stats": [winner]}) == 1
                successor_running = False
                assert len(successor) == 1
                assert runtime.beta.acquire_lease(successor[0][0], "contender", 300) is None
            return found

        monkeypatch.setattr(runtime.beta, "get_docs", get_docs)
        monkeypatch.setattr(runtime.beta, "release_lease", release_lease)
        try:
            with pytest.raises(BetaRateLimitError, match="lease"):
                record(runtime, project, {"stats": [COUNTS]})
            name, holder = successor[0]
            assert runtime.beta.acquire_lease(name, "contender", 300) is None
            assert runtime.beta.acquire_lease(name, holder, 300) == {}
            assert (
                runtime.beta.get_doc(project, "line_stats", SHA).payload["added"]
                == winner["added"]
            )
        finally:
            for name, holder in successor:
                original_release(name, holder, completed=True)
        return

    source_id = _session(runtime, project)
    refresh(runtime, entity)
    baseline = refresh(runtime, entity)  # Leave a replaced generation for cleanup fencing.
    original_read = SessionPullRequestStore.read_many
    original_put, original_delete = runtime.beta.put_doc, runtime.beta.delete_doc_by_raw_key
    original_checkpoint = runtime.beta.checkpoint_lease
    original_acquire = runtime.beta.acquire_lease
    interrupted, winner_running = False, False
    winner_url, late_url = URL + "9", URL + "8"
    winner_marker: dict[str, Any] = {}
    stale_state: dict[str, Any] = {}

    def read_many(self: Any, ids: list[str], *, strict: bool = False) -> Any:
        sources = original_read(self, ids, strict=strict)
        url = winner_url if winner_running else late_url
        return {
            key: SessionPullRequests(
                [replace(pr, url=url) for pr in value.entries], synced=value.synced
            )
            for key, value in sources.items()
        }

    def interrupt() -> None:
        nonlocal interrupted, winner_running, winner_marker
        interrupted, winner_running = True, True
        clock.now += 301
        winner_marker = refresh(runtime, entity)
        # A successor may first finish a fully gathered generation before starting its own.
        if {doc.payload["item"]["url"] for doc in snapshot_page(runtime.beta, project).items} != {
            winner_url
        }:
            winner_marker = refresh(runtime, entity)
        winner_running = False

    def put_doc(*args: Any, **kwargs: Any) -> Any:
        kind, value = args[1], args[3]
        assert kwargs.get("lease") is not None
        phase = None
        if kind == "merged_prs":
            phase = "row"
        elif kind == "merged_prs_refresh":
            if value.get("building"):
                phase = "pending"
            elif value.get("generation") != baseline["generation"]:
                phase = "complete"
        if not interrupted and takeover == phase:
            interrupt()
        return original_put(*args, **kwargs)

    def delete_doc(*args: Any, **kwargs: Any) -> Any:
        if not interrupted and takeover == "delete":
            interrupt()
        return original_delete(*args, **kwargs)

    def checkpoint(*args: Any, **kwargs: Any) -> Any:
        nonlocal winner_running, winner_marker
        state = kwargs.get("state", {})
        if not interrupted and state.get("phase") == "tickets":
            stale_state.update(state)
            interrupt()
            winner_running = True
            prior_generation = winner_marker["generation"]
            winner_marker = refresh(runtime, entity)
            winner_running = False
            assert winner_marker["generation"] != prior_generation
        return original_checkpoint(*args, **kwargs)

    def acquire_lease(*args: Any, **kwargs: Any) -> Any:
        assert "state" not in kwargs, "Refresh checkpoints must not re-acquire a lease"
        return original_acquire(*args, **kwargs)

    monkeypatch.setattr(SessionPullRequestStore, "read_many", read_many)
    monkeypatch.setattr(runtime.beta, "put_doc", put_doc)
    monkeypatch.setattr(runtime.beta, "delete_doc_by_raw_key", delete_doc)
    monkeypatch.setattr(runtime.beta, "acquire_lease", acquire_lease)
    if takeover == "checkpoint":
        monkeypatch.setattr(runtime.beta, "checkpoint_lease", checkpoint)
    with pytest.raises(BetaRateLimitError, match="lease"):
        refresh(runtime, entity)
    assert interrupted and winner_marker["complete"] is True
    docs = snapshot_page(runtime.beta, project).items
    assert [(doc.key, doc.payload["item"]) for doc in docs] == [
        (
            f"{winner_marker['generation']}:{pr_key(winner_url)}",
            {
                "v": 1,
                "url": winner_url,
                "merged_at": None,
                "session_id": source_id,
                "ticket_ids": [],
                "ticket_count": 0,
            },
        )
    ]
    assert runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload == winner_marker
    if takeover == "checkpoint":
        name = pr_metrics._writer_name(project)
        assert (
            stale_state
            and original_acquire(name, "recovery", 60, state=stale_state) == stale_state
        )
        runtime.beta.release_lease(name, "recovery")
        recovered = refresh(runtime, entity)
        assert recovered["complete"] is True
        assert recovered["generation"] != winner_marker["generation"]


def test_a_refresh_reads_all_event_pages_and_excludes_cancelled_tickets(
    runtime: FactoryRuntime, project: str, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity = _project(runtime, project)
    caller = FactoryCaller(None, entity, LEVEL_MANAGE)
    runtime.settings.update_stages(
        project,
        actor=EventActor(),
        moves={},
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
                {
                    "id": "cancelled",
                    "name": "Cancelled",
                    "is_complete": True,
                    "outcome": "cancelled",
                },
            ]
        },
    )
    entity = _project(runtime, project)
    caller = FactoryCaller(None, entity, LEVEL_MANAGE)
    ticket = _ticket(runtime, project, None, done=False)
    for number in range(101):
        runtime.tickets.append_event(
            project, ticket, kind="comment", actor=EventActor(), payload={"text": str(number)}
        )
    runtime.tickets.append_event(
        project,
        ticket,
        kind="output",
        actor=EventActor(),
        payload={"type": "pull_request", "url": URL},
    )
    tickets.update_ticket(runtime, caller, ticket, stage_id="done")
    tickets.update_ticket(runtime, caller, ticket, stage_id="open")
    tickets.update_ticket(runtime, caller, ticket, stage_id="done")
    events = list(
        reversed(runtime.tickets.list_events(project, ticket, newest_first=True, limit=3).items)
    )
    done_moves = [
        event
        for event in events
        if event.kind == "updated" and event.payload.get("changes", {}).get("stage_id") == "done"
    ]
    assert len(done_moves) == 2
    with get_or_create_engine(db_uri).begin() as connection:
        from omnigent.db.db_models import SqlProjectTicketEvent

        for index, event in enumerate(done_moves):
            connection.execute(
                sa.update(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.workspace_id == 0,
                    SqlProjectTicketEvent.project_id == project,
                    SqlProjectTicketEvent.ticket_id == ticket,
                    SqlProjectTicketEvent.id == event.id,
                )
                .values(created_at=100 + index)
            )
    cancelled = _ticket(runtime, project, URL + "8")
    tickets.update_ticket(runtime, caller, cancelled, stage_id="cancelled")
    # Tickets and stage definitions are pinned to W; session PRs stay live during the build.
    import time as system_time

    watermark = int(system_time.time())
    monkeypatch.setattr(
        pr_metrics,
        "time",
        SimpleNamespace(time=lambda: watermark, monotonic=system_time.monotonic),
    )
    assert pr_metrics.refresh(runtime, entity)["building"] is True
    tickets.update_ticket(runtime, caller, ticket, stage_id="open")
    reopened = runtime.tickets.list_events(project, ticket, newest_first=True, limit=1).items[0]
    future_ticket = _ticket(runtime, project, URL + "9")
    live_session = _session(runtime, project, URL + "10")
    from omnigent.db.db_models import SqlProjectTicket

    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.id == reopened.id,
            )
            .values(created_at=watermark + 1)
        )
        connection.execute(
            sa.update(SqlProjectTicket)
            .where(SqlProjectTicket.project_id == project, SqlProjectTicket.id == future_ticket)
            .values(created_at=watermark + 1)
        )
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.ticket_id == future_ticket,
            )
            .values(created_at=watermark + 1)
        )

    runtime.settings.update_stages(
        project,
        actor=EventActor(),
        moves={},
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
                {"id": "cancelled", "name": "Cancelled", "is_complete": True, "outcome": "done"},
            ]
        },
    )
    completed = refresh(runtime, _project(runtime, project))
    assert completed["started_at"] == watermark and completed["count"] == 2
    result = {
        doc.payload["item"]["url"]: doc.payload["item"]
        for doc in snapshot_page(runtime.beta, project).items
    }
    assert set(result) == {URL, URL + "10"}
    assert result[URL]["ticket_ids"] == [ticket] and result[URL]["merged_at"] == 101
    assert result[URL]["session_id"] is None and result[URL]["ticket_count"] == 1
    assert result[URL + "10"]["session_id"] == live_session
    assert result[URL + "10"]["ticket_count"] == 0


def test_merged_pr_cursor_slots_reuse_expire_and_enforce_caps(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.factory.beta import store as beta_store
    from omnigent.server.auth import RESERVED_USER_LOCAL

    generation = "a" * 32
    position = (generation + ":" + "b" * 32).encode().hex()
    assert pr_metrics._cursor_key(None, 0, int(clock.now) // 86_400) == pr_metrics._cursor_key(
        RESERVED_USER_LOCAL, 0, int(clock.now) // 86_400
    )
    assert (
        len(
            {
                pr_metrics._cursor_key("alice@example.com", slot, int(clock.now) // 86_400)
                for slot in range(4)
            }
        )
        == 4
    )
    tokens = []
    for _ in range(5):
        tokens.append(
            pr_metrics._start_cursor(store, project, None, generation, 1, position, int(clock.now))
        )
        clock.now += 1
    assert [pr_metrics._parse_cursor(token)[1] for token in tokens] == [0, 1, 2, 3, 0]
    docs = store.get_docs(
        project,
        "merged_prs_cursor",
        [pr_metrics._cursor_key(None, i, int(clock.now) // 86_400) for i in range(4)],
    )
    assert len(docs) == 4
    assert (
        docs[pr_metrics._cursor_key(None, 0, int(clock.now) // 86_400)].payload["nonce"]
        == tokens[4].split(".")[3]
    )
    # An expired slot wins over an unused slot; a new slot wins over a live one.
    other = uuid.uuid4().hex
    first = pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
    clock.now += 900
    renewed = pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
    assert pr_metrics._parse_cursor(first)[1] == pr_metrics._parse_cursor(renewed)[1] == 0
    spec = kinds.DOC_KINDS["merged_prs_cursor"]
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", replace(spec, cap=4))
    with pytest.raises(pr_metrics.BetaRevisionConflictError):
        pr_metrics._start_cursor(
            store, project, "new@example.com", generation, 1, position, int(clock.now)
        )
    # If a new slot cannot fit, a caller's oldest existing slot is reused.
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", replace(spec, cap=1))
    assert (
        pr_metrics._parse_cursor(
            pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
        )[1]
        == 0
    )
    counts = _docs(db_uri, project, kinds.COUNTER_KIND_CODE)
    assert counts[b"total"][0]["n"] == counts[(120).to_bytes(2, "big")][0]["n"] == 4
    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 4)
    with pytest.raises(BetaCapError, match="all kinds"):
        store.put_doc(project, "line_stats", SHA, {"v": 1})
    # Each day creates fresh slots while the old ones retain their physical expiry.
    expiry = store.get_doc(
        other, "merged_prs_cursor", pr_metrics._cursor_key(None, 0, int(clock.now) // 86_400)
    ).expires_day
    assert expiry is not None
    clock.now = (expiry + 1) * 86_400
    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 50_000)
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", spec)
    fresh = pr_metrics._start_cursor(store, other, None, generation, 1, position, int(clock.now))
    assert fresh
    # Rollback: both deletion paths work with kind 120 absent from the registry.
    monkeypatch.delitem(kinds.DOC_KINDS, "merged_prs_cursor")
    assert store.purge_steps()[0]().deleted == 5
    assert len(_docs(db_uri, other, 120)) == 1
    assert _docs(db_uri, project, kinds.COUNTER_KIND_CODE)[b"total"][0]["n"] == 0
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs_cursor", spec)
    clock.now += 1
    pr_metrics._start_cursor(store, project, None, generation, 1, position, int(clock.now))
    monkeypatch.delitem(kinds.DOC_KINDS, "merged_prs_cursor")
    while store.delete_project(project):
        pass
    assert _docs(db_uri, project, 120) == {}


def test_merged_pr_cursor_races_and_rate_preserve_positions(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    generation = "a" * 32
    position = (generation + ":" + "b" * 32).encode().hex()
    get_docs, barrier = store.get_docs, threading.Barrier(2, timeout=20)

    def read_slots(*args: Any, **kwargs: Any) -> Any:
        result = get_docs(*args, **kwargs)
        barrier.wait()
        return result

    def start() -> str | None:
        with workspace_scope(0):
            try:
                return pr_metrics._start_cursor(
                    store, project, None, generation, 1, position, int(clock.now)
                )
            except BetaStoreError:
                return None

    with monkeypatch.context() as patch:
        patch.setattr(store, "get_docs", read_slots)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: start(), range(2)))
    assert sum(token is not None for token in results) == 2
    assert len(set(results)) == 2
    token = next(token for token in results if token is not None)
    day, slot, nonce = pr_metrics._parse_cursor(token)

    def advance() -> str:
        with workspace_scope(0):
            return pr_metrics._advance_cursor(
                store,
                project,
                None,
                day,
                slot,
                nonce,
                generation,
                1,
                (generation + ":" + "c" * 32).encode().hex(),
                int(clock.now),
            )

    with ThreadPoolExecutor(2) as pool:
        assert len(set(pool.map(lambda _: advance(), range(2)))) == 1
    state = store.get_doc(project, "merged_prs_cursor", pr_metrics._cursor_key(None, slot, day))
    assert state is not None
    assert state.payload["prev_nonce"] == nonce and state.payload["prev_after"] == position
    # Exhaust only this kind's bucket; a refused CAS leaves the position intact.
    for _ in range(50):
        try:
            advance()
        except BetaRateLimitError:
            break
    else:
        pytest.fail("The cursor write budget was not charged")
    assert store.get_doc(project, "merged_prs_cursor", state.key) == state
    assert store.put_doc(project, "line_stats", SHA, {"v": 1}) is True
    clock.now += 1
    assert advance().endswith(state.payload["nonce"])

    claims: list[bool] = []

    def lose_claim(*_args: Any, insert_only: bool = False, **_kwargs: Any) -> bool:
        claims.append(insert_only)
        return False

    with monkeypatch.context() as patch:
        patch.setattr(store, "put_doc", lose_claim)
        with pytest.raises(pr_metrics.BetaRevisionConflictError, match="No room to continue"):
            pr_metrics._start_cursor(
                store, uuid.uuid4().hex, None, generation, 1, position, int(clock.now)
            )
    assert claims == [True] * 4

    # Exercise context, replay and expiry through the owning page service.
    monkeypatch.setattr(pr_metrics, "time", SimpleNamespace(time=clock))
    for number in range(4):
        url = URL + str(number)
        store.put_doc(
            project,
            "merged_prs",
            f"{generation}:{pr_key(url)}",
            {
                "v": 1,
                "url": url,
                "merged_at": None,
                "session_id": "b" * 32,
                "ticket_ids": [],
                "ticket_count": 0,
            },
        )
    head = {"v": 1, "complete": True, "generation": generation, "refreshed_at": 0, "count": 4}
    store.put_doc(project, "merged_prs_refresh", "refresh", head)
    caller = "alice@example.com"

    def read(
        after: str | None = None, *, board: str = project, user: str = caller, limit: int = 1
    ) -> dict[str, Any]:
        return pr_metrics.merged_pr_page(
            store, board, user, lambda ids: ids, after=after, limit=limit
        )

    token = read()["next_cursor"]
    other = uuid.uuid4().hex
    store.put_doc(other, "merged_prs_refresh", "refresh", head)
    for context in ({"user": "bob@example.com"}, {"limit": 2}, {"board": other}):
        with pytest.raises(BetaStoreError):
            read(token, **context)
    day, slot, _ = pr_metrics._parse_cursor(token)
    key = pr_metrics._cursor_key(caller, slot, day)
    saved = store.get_doc(project, "merged_prs_cursor", key).payload
    for change in ({"endpoint": "line-stats"}, {"generation": "0" * 32}, {"project": other}):
        store.put_doc(project, "merged_prs_cursor", key, {**saved, **change})
        with pytest.raises(BetaStoreError):
            read(token)
    store.put_doc(project, "merged_prs_cursor", key, saved)
    with monkeypatch.context() as patch:
        patch.setattr(pr_metrics, "time", SimpleNamespace(time=lambda: clock.now - 6))
        with pytest.raises(BetaStoreError):
            read(token)
    with monkeypatch.context() as patch:
        patch.setattr(pr_metrics, "time", SimpleNamespace(time=lambda: clock.now - 5))
        second = read(token)
    with recorded_statements(db_uri) as statements:
        assert read(token) == second
    assert not any(
        sql.lstrip().startswith(("INSERT", "UPDATE", "DELETE")) and "beta_factory_docs" in sql
        for sql in statements
    )
    current = read(second["next_cursor"])["next_cursor"]
    with pytest.raises(BetaStoreError):
        read(token)  # Older than the one permitted replay position.
    with monkeypatch.context() as patch:
        patch.setattr(pr_metrics, "time", SimpleNamespace(time=lambda: clock.now + 899))
        assert read(current)["next_cursor"] is None
    with monkeypatch.context() as patch:
        patch.setattr(pr_metrics, "time", SimpleNamespace(time=lambda: clock.now + 900))
        with pytest.raises(BetaStoreError):
            read(current)
    store.put_doc(project, "merged_prs_refresh", "refresh", {**head, "generation": "c" * 32})
    with pytest.raises(BetaStoreError):
        read(current)
    store.put_doc(project, "merged_prs_refresh", "refresh", head)
    with monkeypatch.context() as patch:
        patch.setitem(
            kinds.DOC_KINDS,
            "merged_prs_cursor",
            replace(kinds.DOC_KINDS["merged_prs_cursor"], cap=0),
        )
        assert read(limit=50)["next_cursor"] is None
        with pytest.raises(pr_metrics.BetaRevisionConflictError):
            read(user="new@example.com")

    def rate_refusal(*_args: Any, **_kwargs: Any) -> Any:
        raise BetaRateLimitError("cursor rate", retry_after_seconds=1)

    with monkeypatch.context() as patch:
        patch.setattr(store, "put_doc", rate_refusal)
        assert read(limit=50)["next_cursor"] is None
        with pytest.raises(BetaRateLimitError):
            read(user="new@example.com")


@pytest.mark.parametrize("finish_after_page", [False, True])
def test_merged_pr_page_keeps_publication_and_gate_boundaries(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    finish_after_page: bool,
) -> None:
    store, entity = runtime.beta, _project(runtime, project)
    monkeypatch.setattr(store, "_gate", runtime.beta_open)
    monkeypatch.setattr(pr_metrics, "time", SimpleNamespace(time=clock))
    initial = refresh(runtime, entity)
    _session(runtime, project, URL)
    _session(runtime, project, URL + "8")
    original_get, original_list, original_put = store.get_doc, store.list_docs, store.put_doc
    paused, writes, finished = False, 0, False

    def read(after: str | None = None, *, limit: int = 50) -> dict[str, Any]:
        return pr_metrics.merged_pr_page(
            store, project, None, lambda ids: ids, after=after, limit=limit
        )

    def get_doc(*args: Any, **kwargs: Any) -> Any:
        nonlocal paused
        doc = original_get(*args, **kwargs)
        if args[1] == "merged_prs_refresh" and not paused:
            paused = True
            with pytest.raises(BetaRateLimitError, match="Interrupted refresh"):
                refresh(runtime, entity)
        return doc

    def put_doc(*args: Any, **kwargs: Any) -> Any:
        nonlocal writes
        if args[1] == "merged_prs":
            writes += 1
            if writes == 2:
                raise BetaRateLimitError("Interrupted refresh", retry_after_seconds=1)
        return original_put(*args, **kwargs)

    def list_docs(*args: Any, **kwargs: Any) -> Any:
        nonlocal finished
        page = original_list(*args, **kwargs)
        if (
            args[1] == "merged_prs"
            and kwargs.get("prefix") == initial["generation"] + ":"
            and paused
            and finish_after_page
            and not finished
        ):
            finished = True
            completed = refresh(runtime, entity)
            assert completed["complete"] is True
            assert completed["refreshed_at"] == initial["refreshed_at"]
        return page

    # Publish after the captured marker, and optionally finish after its page.
    with monkeypatch.context() as patch:
        patch.setattr(store, "get_doc", get_doc)
        patch.setattr(store, "put_doc", put_doc)
        patch.setattr(store, "list_docs", list_docs)
        if finish_after_page:
            with pytest.raises(BetaStoreError, match="Restart merged PR pagination"):
                read()
        else:
            body = read()
            assert body["items"] == [] and body["refresh"]["count"] == 0
            assert body["refresh"]["generation"] == initial["generation"]
            assert body["refresh"]["complete"] is True and body["refresh"]["building"] is True
    assert paused
    if finish_after_page:
        assert finished
        return
    # The remaining continuation and gate scenarios run once, after recovery.
    assert refresh(runtime, entity)["count"] == 2
    first = read(limit=1)
    assert len(first["items"]) == 1 and first["next_cursor"]
    generation_a = first["refresh"]["generation"]
    _session(runtime, project, URL + "9")
    interrupted_scans: list[bool] = []

    def rebuild_during_continuation(*args: Any, **kwargs: Any) -> Any:
        page = original_list(*args, **kwargs)
        if (
            args[1] == "merged_prs"
            and kwargs.get("prefix") == generation_a + ":"
            and not interrupted_scans
        ):
            interrupted_scans.append(True)
            for _ in range(10):
                pr_metrics.refresh(runtime, entity)
                pending = original_get(project, "merged_prs_refresh", "refresh")
                if pending.payload.get("building"):
                    break
            assert (
                pending.payload["complete"] is True
                and pending.payload["generation"] == generation_a
            )
            assert pending.payload["building_generation"] != generation_a
        return page

    with monkeypatch.context() as patch:
        patch.setattr(store, "list_docs", rebuild_during_continuation)
        continued = read(first["next_cursor"], limit=1)
    assert interrupted_scans == [True]
    assert continued["refresh"]["generation"] == generation_a
    assert continued["refresh"]["complete"] is True and continued["refresh"]["building"] is True
    assert len(continued["items"]) == 1 and continued["next_cursor"] is None
    completed = refresh(runtime, entity)
    assert completed["complete"] is True and completed["generation"] != generation_a
    with pytest.raises(BetaStoreError, match="Restart merged PR pagination"):
        read(first["next_cursor"], limit=1)
    current = read()
    assert len(current["items"]) == 3 and current["refresh"]["count"] == 3
    assert current["refresh"]["generation"] == completed["generation"]
    scans: list[bool] = []

    def gate_off_during_scan(*args: Any, **kwargs: Any) -> Any:
        scans.append(True)
        runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
        assert runtime.project(project) is not None and runtime.beta_open(project) is False
        try:
            with recorded_statements(engines=[store._engine]) as closed_statements:
                try:
                    return original_list(*args, **kwargs)
                finally:
                    assert closed_statements == []
        finally:
            runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
            assert runtime.project(project) is not None and runtime.beta_open(project) is True

    with monkeypatch.context() as patch:
        patch.setattr(store, "list_docs", gate_off_during_scan)
        with pytest.raises(BetaStoreError, match="Factory is off"):
            read()
    assert scans == [True]
    recovered = read()
    assert len(recovered["items"]) == 3 and recovered["refresh"] == current["refresh"]


def test_recorded_build_budget_counts_current_bindings_and_rejects_unbounded_queries(
    runtime: FactoryRuntime, project: str
) -> None:
    sessions = {_session(runtime, project) for _ in range(3)}
    conversations = runtime.conversation_store
    assert conversations is not None
    prs = SessionPullRequestStore(conversations.storage_location)
    original = SessionPullRequestStore.read_many
    engines = [runtime.beta._engine, get_or_create_engine(conversations.storage_location)]
    with runtime.beta._engine.connect() as connection:
        connection.execute(sa.select(SqlBetaFactoryDoc).limit(101)).all()
        for limit in (2, 101):
            with recorded_build_budget(engines) as cached_query:
                connection.execute(sa.select(SqlBetaFactoryDoc).limit(limit)).all()
            assert cached_query["reads"] == limit
    with recorded_build_budget(engines) as calibration:
        assert len(original(prs, sorted(sessions)[:3], strict=True)) == 3
        assert runtime.beta.acquire_lease("budget-calibration", "reader", 60) is not None
    assert calibration["reads"] >= 3 and calibration["writes"] >= 1
    runtime.beta.release_lease("budget-calibration", "reader", completed=True)

    def forget_in_binding(
        _conn: Any, _cursor: Any, _sql: str, _params: Any, context: Any, _many: bool
    ) -> None:
        for binding, name in context.compiled.bind_names.items():
            if binding.expanding:
                context._expanded_parameters.pop(name, None)
                context.compiled_parameters[0].pop(name, None)

    sa.event.listen(runtime.beta._engine, "before_cursor_execute", forget_in_binding)
    try:
        with pytest.raises(AssertionError, match="Missing IN parameter"):
            with recorded_build_budget(engines), runtime.beta._engine.connect() as connection:
                connection.execute(
                    sa.select(SqlBetaFactoryDoc).where(
                        SqlBetaFactoryDoc.workspace_id == DEFAULT_WORKSPACE_ID,
                        SqlBetaFactoryDoc.project_id == project,
                        SqlBetaFactoryDoc.kind == 103,
                        SqlBetaFactoryDoc.doc_key.in_([b"a", b"b"]),
                    )
                )
    finally:
        sa.event.remove(runtime.beta._engine, "before_cursor_execute", forget_in_binding)
    with pytest.raises(AssertionError, match="complete primary-key constraints"):
        with recorded_build_budget(engines), runtime.beta._engine.connect() as connection:
            connection.execute(sa.select(SqlBetaFactoryDoc))
    with pytest.raises(AssertionError, match="complete primary-key constraints"):
        with recorded_build_budget(engines), runtime.beta._engine.begin() as connection:
            connection.execute(sa.update(SqlBetaFactoryDoc).values(updated_at=0))


@pytest.mark.parametrize("page_max", [2, pr_metrics_build.BATCH])
def test_refresh_reads_session_sources_in_strict_batches(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    page_max: int,
    record_property: Callable[[str, object], None],
) -> None:
    conversations = runtime.conversation_store
    assert conversations is not None
    # Reuse one canonical PR so this tests source batches without a large write batch.
    sessions = {_session(runtime, project) for _ in range(2 * pr_metrics_build.BATCH + 1)}
    original = SessionPullRequestStore.read_many
    prs = SessionPullRequestStore(conversations.storage_location)
    linked = original(prs, sorted(sessions), strict=True)
    representative = min(
        sessions, key=lambda key: pr_metrics._session_claim(key, linked[key].entries[0])
    )
    expected = {
        "v": 1,
        "url": URL,
        "merged_at": None,
        "session_id": representative,
        "ticket_ids": [],
        "ticket_count": 0,
    }
    engines = [runtime.beta._engine, get_or_create_engine(conversations.storage_location)]
    batches: list[list[str]] = []

    def read_many(self: Any, ids: list[str], *, strict: bool = False) -> Any:
        assert strict is True
        batches.append(list(ids))
        assert len(ids) <= pr_metrics_build.BATCH
        return original(self, ids, strict=strict)

    monkeypatch.setattr(SessionPullRequestStore, "read_many", read_many)
    monkeypatch.setattr(pr_metrics, "SESSION_PAGE_MAX", page_max)
    with recorded_statements(engines=engines) as statements:
        with recorded_build_budget(engines) as budget:
            result = pr_metrics.refresh(runtime, _project(runtime, project))
        assert budget["reads"] <= 600 and budget["writes"] <= 200 and budget["deletes"] <= 200
        assert result["building"] is True and result["complete"] is False
        assert result["generation"] is None and result["count"] is None
        for _ in range(100):
            if result["complete"]:
                break
            with recorded_build_budget(engines) as budget:
                result = pr_metrics.refresh(runtime, _project(runtime, project))
            assert budget["reads"] <= 600 and budget["writes"] <= 200 and budget["deletes"] <= 200
    assert result["complete"] is True and result["count"] == 1
    assert [len(batch) for batch in batches] == [page_max] * (len(sessions) // page_max) + [1]
    assert [item for batch in batches for item in batch] == sorted(sessions)
    pages = [
        sql for sql in statements if sql.startswith("SELECT omnigent_conversation_metadata.id ")
    ]
    assert len(pages) == len(batches)
    for index, sql in enumerate(pages):
        assert "omnigent_conversation_metadata.workspace_id =" in sql
        assert "omnigent_conversation_metadata.project_id =" in sql
        assert "ORDER BY omnigent_conversation_metadata.id" in sql and "LIMIT" in sql
        assert ("omnigent_conversation_metadata.id >" in sql) is (index > 0)
    record_property("session_page_sql", pages[1])
    key = f"{result['generation']}:{pr_key(URL)}"
    assert (
        runtime.beta.get_doc(
            project, "merged_prs", snapshot_key(runtime.beta, project, key)
        ).payload["item"]
        == expected
    )


@pytest.mark.parametrize("corrupt", [False, True])
def test_merged_pr_pages_traverse_hidden_and_alternating_full_inventory(
    runtime: FactoryRuntime,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    corrupt: bool,
) -> None:
    clock.now = 1_800_000_000
    monkeypatch.setattr(pr_metrics, "time", SimpleNamespace(time=clock, monotonic=time.monotonic))
    generation, hidden_session = "a" * 32, "b" * 32
    urls = [URL + str(number) for number in range(10_000, 10_033)]
    for url in urls:
        clock.now += 1
        runtime.beta.put_doc(
            project,
            "merged_prs",
            f"{generation}:{pr_key(url)}",
            {
                "v": 1,
                "url": url,
                "merged_at": None,
                "session_id": hidden_session,
                "ticket_ids": [],
                "ticket_count": 0,
            },
        )
    runtime.beta.put_doc(
        project,
        "merged_prs_refresh",
        "refresh",
        {
            "v": 1,
            "complete": True,
            "generation": generation,
            "refreshed_at": 0,
            "count": len(urls),
        },
    )
    keys = sorted(pr_key(url) for url in urls)
    damaged = {1, 16, 31} if corrupt else set()
    if corrupt:
        clock.now += 1
        runtime.beta.update_doc(
            project,
            "merged_prs",
            f"{generation}:{keys[31]}",
            lambda doc: {**doc, "v": 99},
        )
        with get_or_create_engine(db_uri).begin() as connection:
            for index in (1, 16):
                changes = (
                    {"doc_key": f"{generation}:{keys[index][:-1]}".encode() + b"\xff"}
                    if index == 1
                    else {"payload": sa.type_coerce(b"damaged", sa.LargeBinary)}
                )
                connection.execute(
                    sa.update(SqlBetaFactoryDoc)
                    .where(
                        SqlBetaFactoryDoc.workspace_id == 0,
                        SqlBetaFactoryDoc.project_id == project,
                        SqlBetaFactoryDoc.kind == kinds.DOC_KINDS["merged_prs"].code,
                        SqlBetaFactoryDoc.doc_key == f"{generation}:{keys[index]}".encode(),
                    )
                    .values(**changes)
                )
    physical_reads = record_doc_reads(runtime.beta, monkeypatch)
    for alternating in (False, True):
        expected_keys = (
            [key for index, key in enumerate(keys) if index % 2 == 0 and index not in damaged]
            if alternating
            else []
        )
        if alternating:
            for key in expected_keys:
                clock.now += 1
                runtime.beta.update_doc(
                    project,
                    "merged_prs",
                    f"{generation}:{key}",
                    lambda doc: {**doc, "ticket_count": 1},
                )
        cursor, gathered, page_count, total_reads, unreadable = None, [], 0, 0, 0
        while True:
            clock.now += 1
            physical_reads.clear()
            page = pr_metrics.merged_pr_page(
                runtime.beta, project, None, lambda _ids: set(), limit=1, after=cursor
            )
            assert sum(physical_reads) <= 2, physical_reads
            assert page["unreadable"] == int(page_count in damaged)
            unreadable += page["unreadable"]
            total_reads += sum(physical_reads)
            gathered.extend(pr_key(row["url"]) for row in page["items"])
            assert all(row["session_id"] is None for row in page["items"])
            cursor = page["next_cursor"]
            if cursor:
                assert re.fullmatch(r"m2\.[0-9]{5}\.[0-3]\.[0-9a-f]{32}", cursor)
                assert all(key not in cursor and key.encode().hex() not in cursor for key in keys)
            assert page["refresh"]["count"] == len(urls)
            page_count += 1
            assert page_count <= len(urls)
            if cursor is None:
                break
        assert page_count == len(urls) and total_reads == 2 * len(urls) - 1
        assert unreadable == len(damaged)
        assert gathered == expected_keys and len(set(gathered)) == len(gathered)
