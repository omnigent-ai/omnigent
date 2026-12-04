"""Bounded PR derivation, resumable rebuilds and caller-reported line counts."""

from __future__ import annotations

import hashlib
import json
import random
import string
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
from omnigent.db.db_models import SqlConversationMetadata, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.factory import tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.beta import kinds, pr_metrics
from omnigent.factory.beta.pr_metrics import (
    RecordLineStats,
    canonical_pr_url,
    derive,
    pr_key,
    record,
    refresh,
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
from omnigent.factory.ticket_store import EventActor, Page
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.session_pull_requests import parse_reports
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.session_pull_request_store import (
    FetchedState,
    SessionPullRequests,
    SessionPullRequestStore,
    StoredPullRequest,
)
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import COUNTS, URL, FakeClock, _docs, _project, _session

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


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("HTTPS://EXAMPLE.COM/team/repo/pull/7", URL),
        (URL + "/files", URL),
        (URL + "/commits?x=1#comment", URL),
        (URL + "?x=1", URL),
        (URL + "/", URL),
        ("HTTPS://EXAMPLE.COM/Team/Repo/pull/7", "https://example.com/Team/Repo/pull/7"),
        ("https://example.com/Team/Repo/pull/7/files", "https://example.com/Team/Repo/pull/7"),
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
def test_urls_are_canonicalized_without_changing_repository_case(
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


def test_pr_keys_preserve_canonical_identity_and_distinct_namespaces() -> None:
    assert len(pr_key(URL)) == 32
    assert pr_key(URL + "/files") == pr_key(URL)
    assert pr_key("https://example.com/Team/Repo/pull/7") != pr_key(URL)
    assert pr_key("https://gitlab.com/Team/Space/pull/42/Repo/-/merge_requests/7") != pr_key(
        "https://gitlab.com/Team/Space/pull/42/Other/-/merge_requests/9"
    )
    assert pr_key("https://code.example.com/Team/Space/pull/42/Repo/-/merge_requests/7") != pr_key(
        "https://code.example.com/Team/Space/pull/42/Other/-/merge_requests/9"
    )


@pytest.mark.parametrize(
    ("url", "output_url", "canonical"),
    [
        pytest.param(URL, URL, URL, id="example.com"),
        pytest.param(
            "https://github.com/team/repo/pull/7",
            "https://github.com/Team/Repo/pull/7",
            "https://github.com/team/repo/pull/7",
            id="github.com",
        ),
    ],
)
def test_both_sources_deduplicate_and_the_strongest_session_claim_wins(
    runtime: FactoryRuntime, project: str, url: str, output_url: str, canonical: str
) -> None:
    suffix = "?_a=files" if "/pullrequest/" in url else "/files"
    attached = _session(runtime, project, url + suffix, relationship="attached")
    created = _session(runtime, project, url)
    _session(runtime, project, url + "8", state="OPEN")
    first = _ticket(runtime, project, output_url)
    second = _ticket(runtime, project, output_url + "?tab=checks")
    _ticket(runtime, project, url + "9", done=False)
    _ticket(runtime, project, None)
    entity = _project(runtime, project)
    items = derive(runtime, entity)
    assert set(items) == {pr_key(canonical)}
    item = items[pr_key(canonical)]
    assert item["url"] == canonical
    assert item["session_id"] == created != attached
    assert set(item["ticket_ids"]) == {first, second}
    assert item["ticket_count"] == 2
    assert item["merged_at"] == min(
        event.created_at
        for ticket in (first, second)
        for event in runtime.tickets.list_events(project, ticket).items
        if event.kind == "updated" and event.payload.get("changes", {}).get("stage_id") == "done"
    )
    # Refresh deletes noncanonical stored keys before writing the canonical entry.
    old_key = hashlib.sha256(output_url.encode()).hexdigest()[:32]
    runtime.beta.put_doc(project, "merged_prs", old_key, {"v": 1, "url": output_url})
    assert refresh(runtime, entity)["count"] == 1
    assert [doc.key for doc in runtime.beta.list_docs(project, "merged_prs").items] == [
        pr_key(canonical)
    ]


def test_equal_rank_session_claims_use_time_then_id_in_either_order() -> None:
    source = StoredPullRequest(
        URL, "github", "example.com", "team/repo", 7, "created", 10, 30, state="MERGED"
    )
    claims = [
        ("1" * 32, SessionPullRequests([replace(source, first_seen_at=20)], synced=True)),
        ("3" * 32, SessionPullRequests([source], synced=True)),
        ("2" * 32, SessionPullRequests([source], synced=True)),
    ]
    for ordered in (claims, list(reversed(claims))):
        items = pr_metrics._session_items(dict(ordered), canonical_pr_url)
        assert set(items) == {URL}
        assert items[URL]["session_id"] == "2" * 32


def test_undated_session_prs_stay_undated_and_other_projects_and_workspaces_do_not_count(
    runtime: FactoryRuntime, project: str
) -> None:
    _session(runtime, project)
    _session(runtime, uuid.uuid4().hex, URL + "8")
    with workspace_scope(7):
        _session(runtime, project, URL + "9")
    assert [
        item["merged_at"] for item in derive(runtime, _project(runtime, project)).values()
    ] == [None]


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
    items = derive(runtime, _project(runtime, project))
    assert set(items) == {pr_key(URL)}
    assert items[pr_key(URL)]["ticket_ids"] == [expected]


def test_refresh_replaces_stale_rows_and_keeps_a_marker(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _project(runtime, project)
    ticket = _ticket(runtime, project)
    assert runtime.beta.get_doc(project, "merged_prs_refresh", "refresh") is None
    assert refresh(runtime, entity)["count"] == 1
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload["complete"] is True
    expected = runtime.beta.get_doc(project, "merged_prs", pr_key(URL))
    assert expected is not None
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.workspace_id == 0,
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == kinds.DOC_KINDS["merged_prs"].code,
                SqlBetaFactoryDoc.doc_key == pr_key(URL).encode(),
            )
            .values(payload={"url": URL})
        )
    assert runtime.beta.list_docs(project, "merged_prs").unreadable == 1
    assert refresh(runtime, entity)["complete"] is True
    assert runtime.beta.get_doc(project, "merged_prs", pr_key(URL)).payload == expected.payload
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), ticket, stage_id="open"
    )
    assert refresh(runtime, entity)["count"] == 0
    assert runtime.beta.list_docs(project, "merged_prs").items == []

    monkeypatch.setitem(
        kinds.DOC_KINDS, "merged_prs", replace(kinds.DOC_KINDS["merged_prs"], cap=2)
    )
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), ticket, stage_id="done"
    )
    stale = _ticket(runtime, project, URL + "8")
    assert refresh(runtime, entity)["count"] == 2
    retained = runtime.beta.get_doc(project, "merged_prs", pr_key(URL))
    stale_key = b"f" * 32
    assert pr_key(URL).encode() < stale_key
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.workspace_id == 0,
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == kinds.DOC_KINDS["merged_prs"].code,
                SqlBetaFactoryDoc.doc_key == pr_key(URL + "8").encode(),
            )
            .values(doc_key=stale_key, payload={"url": URL + "8"})
        )
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), stale, stage_id="open"
    )
    _ticket(runtime, project, URL + "9")
    assert runtime.beta.list_docs(project, "merged_prs").unreadable == 1
    first = runtime.beta.list_docs(project, "merged_prs", limit=1)
    assert first.raw_keys == (pr_key(URL).encode(),) and first.next_cursor
    later = runtime.beta.list_docs(project, "merged_prs", after=first.next_cursor, limit=1)
    assert later.raw_keys == (stale_key,) and later.unreadable == 1
    assert later.next_cursor is None
    with monkeypatch.context() as patch:
        patch.setattr(pr_metrics, "PAGE_MAX", 1)
        completed = refresh(runtime, entity)
    assert completed["complete"] is True and completed["count"] == 2
    assert {doc.payload["url"] for doc in runtime.beta.list_docs(project, "merged_prs").items} == {
        URL,
        URL + "9",
    }
    assert runtime.beta.get_doc(project, "merged_prs", pr_key(URL)) == retained
    physical = _docs(db_uri, project, kinds.DOC_KINDS["merged_prs"].code)
    assert set(physical) == {pr_key(URL).encode(), pr_key(URL + "9").encode()}
    assert stale_key not in physical
    assert {
        key: value[0]["n"]
        for key, value in _docs(db_uri, project, kinds.COUNTER_KIND_CODE).items()
    } == {
        kinds.DOC_KINDS["merged_prs"].code.to_bytes(2, "big"): 2,
        kinds.DOC_KINDS["merged_prs_refresh"].code.to_bytes(2, "big"): 1,
        b"total": 3,
    }


@pytest.mark.parametrize("gate_phase", ["inventory", "deletion"])
def test_refresh_refuses_gate_interruptions_and_retries(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, gate_phase: str
) -> None:
    entity = _project(runtime, project)
    _ticket(runtime, project)
    replacement = _ticket(runtime, project, URL + "9")
    assert refresh(runtime, entity)["count"] == 2
    # Use settings and a fresh project read to reproduce another request updating the gate.
    store = runtime.beta
    monkeypatch.setattr(store, "_gate", runtime.beta_open)
    tickets.update_ticket(
        runtime, FactoryCaller(None, entity, LEVEL_MANAGE), replacement, stage_id="open"
    )
    marker_before = store.get_doc(project, "merged_prs_refresh", "refresh")
    runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
    assert _project(runtime, project) is not None
    with recorded_statements(engines=[store._engine]) as closed_statements:
        with pytest.raises(BetaStoreError, match="Factory is off"):
            refresh(runtime, entity)
    assert closed_statements == []
    runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
    assert _project(runtime, project) is not None
    assert store.get_doc(project, "merged_prs_refresh", "refresh") == marker_before
    method = "list_docs" if gate_phase == "inventory" else "delete_doc_by_raw_key"
    original = getattr(store, method)
    interrupted = []

    def flip_gate(*args: Any, **kwargs: Any) -> Any:
        interrupted.append(True)
        runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
        assert _project(runtime, project) is not None
        assert runtime.beta_open(project) is False
        try:
            return original(*args, **kwargs)
        finally:
            runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
            assert _project(runtime, project) is not None
            assert runtime.beta_open(project) is True

    with monkeypatch.context() as patch:
        patch.setattr(store, method, flip_gate)
        with pytest.raises(BetaStoreError, match="Factory is off"):
            refresh(runtime, entity)
    assert interrupted == [True]
    marker = store.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload["complete"] is False
    assert len(store.list_docs(project, "merged_prs").items) == 2
    assert refresh(runtime, entity)["count"] == 1
    assert [doc.payload["url"] for doc in store.list_docs(project, "merged_prs").items] == [URL]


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
    cached = runtime.beta.list_docs(project, "merged_prs").items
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
        assert runtime.beta.list_docs(project, "merged_prs").items == cached
        marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
        assert marker is not None and marker.payload["complete"] is False
    finally:
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlConversationMetadata).where(*scope).values(pull_requests=original)
            )
    assert refresh(runtime, entity)["complete"] is True
    assert runtime.beta.list_docs(project, "merged_prs").items == cached


@pytest.mark.parametrize("source", ["session", "ticket"])
@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param("https://#x", id="malformed"),
        pytest.param("https://code.example.com/" + "\U0001f600" * 2_010 + "/pull/1", id="unicode"),
        pytest.param("https://code.example.com/" + "\x01" * 2_010 + "/pull/1", id="control"),
    ],
)
def test_refresh_skips_invalid_source_urls_accepted_by_host_reports(
    runtime: FactoryRuntime, project: str, source: str, invalid: str
) -> None:
    session = _session(runtime, project)
    ticket = _ticket(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["count"] == 1
    genuine = runtime.beta.list_docs(project, "merged_prs").items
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
    docs = runtime.beta.list_docs(project, "merged_prs").items
    assert docs == genuine
    assert len(docs) == 1 and docs[0].key == pr_key(URL)
    assert docs[0].payload["session_id"] == session
    assert docs[0].payload["ticket_ids"] == [ticket]
    assert docs[0].payload["ticket_count"] == 1
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload == result
    assert pr_metrics._refresh_status(marker) == result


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
    assert len(runtime.beta.list_docs(project, "merged_prs").items) == 2


def test_source_bounds_refuse_instead_of_publishing_partial_counts(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    sources = {_session(runtime, project, URL + str(index)) for index in range(5)}
    monkeypatch.setattr(pr_metrics, "SOURCE_MAX", 6)
    monkeypatch.setattr(pr_metrics, "SESSION_PAGE_MAX", 2)
    entity = _project(runtime, project)
    with recorded_statements(db_uri) as statements:
        assert refresh(runtime, entity)["count"] == 5
    pages = [
        statement
        for statement in statements
        if statement.startswith("SELECT omnigent_conversation_metadata.id ")
    ]
    assert len(pages) == 3
    for index, statement in enumerate(pages):
        assert "omnigent_conversation_metadata.workspace_id =" in statement
        assert "omnigent_conversation_metadata.project_id =" in statement
        assert "ORDER BY omnigent_conversation_metadata.id" in statement
        assert "LIMIT" in statement
        assert ("omnigent_conversation_metadata.id >" in statement) is (index > 0)
    record_property("session_page_sql", pages[1])
    cached = runtime.beta.list_docs(project, "merged_prs").items
    assert len(cached) == 5 and {doc.payload["session_id"] for doc in cached} == sources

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
    assert runtime.beta.list_docs(project, "merged_prs").items == cached
    assert (
        runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload["complete"] is False
    )

    conversations = runtime.conversation_store
    assert conversations is not None
    for session_id in sorted(sources)[2:]:
        conversations.set_conversation_project(session_id, None)
    monkeypatch.setattr(pr_metrics, "SOURCE_MAX", 2)
    monkeypatch.setattr(pr_metrics, "PAGE_MAX", 1)
    first = _ticket(runtime, project)
    second = _ticket(runtime, project)
    assert set(derive(runtime, _project(runtime, project))[pr_key(URL)]["ticket_ids"]) == {
        first,
        second,
    }
    _ticket(runtime, project)
    with pytest.raises(BetaCapError, match="tickets"):
        refresh(runtime, _project(runtime, project))
    assert (
        runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload["complete"] is False
    )


def test_merged_pr_output_cap_refuses_before_mutating_cached_rows(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["count"] == 1
    cached = runtime.beta.list_docs(project, "merged_prs").items
    spec = kinds.DOC_KINDS["merged_prs"]
    monkeypatch.setitem(kinds.DOC_KINDS, "merged_prs", replace(spec, cap=1))
    _ticket(runtime, project, URL + "8")
    with pytest.raises(BetaCapError, match="merged_prs"):
        refresh(runtime, entity)
    assert runtime.beta.list_docs(project, "merged_prs").items == cached
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload["complete"] is False


def test_event_budget_refuses_before_mutating_derived_rows(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _ticket(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["complete"] is True
    existing = runtime.beta.list_docs(project, "merged_prs").items
    second = _ticket(runtime, project, URL + "8")
    counts = [
        len(runtime.tickets.list_events(project, ticket).items) for ticket in (first, second)
    ]
    budget = max(counts)
    assert all(count <= budget for count in counts) and sum(counts) > budget
    monkeypatch.setattr(pr_metrics, "EVENT_MAX", budget)
    with pytest.raises(BetaCapError, match="events"):
        refresh(runtime, entity)
    assert runtime.beta.list_docs(project, "merged_prs").items == existing
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload["complete"] is False


def test_refresh_accepts_many_tickets_for_one_pr(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session(runtime, project)
    template = runtime.tickets.create_ticket(
        project, title="Shared change", description="", stage_id="done", actor=EventActor()
    )
    event = runtime.tickets.list_events(project, template.id).items[0]
    rng = random.Random(5)
    ticket_ids = sorted(uuid.UUID(int=rng.getrandbits(128)).hex for _ in range(1_100))
    moved = {ticket: (len(ticket_ids) - index) // 2 for index, ticket in enumerate(ticket_ids)}
    sources = [replace(template, id=ticket) for ticket in ticket_ids]
    pages: list[int] = []

    def list_tickets(_project: str, *, after: str | None = None, limit: int) -> Any:
        first = int(after or 0)
        pages.append(first)
        return Page(
            sources[first : first + limit],
            str(first + limit) if first + limit < len(sources) else None,
        )

    def list_events(_project: str, ticket: str, **_kwargs: Any) -> Any:
        return Page(
            [
                replace(event, ticket_id=ticket),
                replace(
                    event,
                    ticket_id=ticket,
                    kind="output",
                    payload={"type": "pull_request", "url": URL},
                ),
                replace(
                    event,
                    ticket_id=ticket,
                    kind="updated",
                    created_at=moved[ticket],
                    payload={"changes": {"stage_id": "done"}},
                ),
            ]
        )

    monkeypatch.setattr(runtime.tickets, "list_tickets", list_tickets)
    monkeypatch.setattr(runtime.tickets, "list_events", list_events)
    assert refresh(runtime, _project(runtime, project))["complete"] is True
    docs = runtime.beta.list_docs(project, "merged_prs").items
    assert len(docs) == 1 and docs[0].key == pr_key(URL)
    payload = docs[0].payload
    assert payload["url"] == URL and payload["session_id"] == session
    assert payload["merged_at"] == min(moved.values())
    assert payload["ticket_count"] == 1_100
    assert (
        payload["ticket_ids"]
        == sorted(ticket_ids, key=lambda ticket: (moved[ticket], ticket))[:20]
    )
    assert pages == list(range(0, 1_100, pr_metrics.PAGE_MAX))
    sources.reverse()
    assert derive(runtime, _project(runtime, project)) == {pr_key(URL): payload}


def test_refresh_checks_every_payload_before_deleting_stale_rows(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["complete"] is True
    previous = runtime.beta.list_docs(project, "merged_prs").items
    rng = random.Random(6)
    oversized_url = (
        "https://example.com/"
        + "".join(rng.choices(string.ascii_letters + string.digits, k=40_000))
        + "/pull/7"
    )
    wanted = {
        pr_key(url): {
            "v": 1,
            "url": url,
            "merged_at": None,
            "session_id": None,
            "ticket_ids": [],
            "ticket_count": 0,
        }
        for url in (URL + "8", oversized_url)
    }
    monkeypatch.setattr(pr_metrics, "derive", lambda *_args, **_kwargs: wanted)
    with pytest.raises(BetaValueTooLargeError):
        refresh(runtime, entity)
    assert runtime.beta.list_docs(project, "merged_prs").items == previous

    class OversizeCipher(_XorCipher):
        def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
            metadata, ciphertext = super().encrypt(plaintext)
            if json.loads(compression.decode(plaintext) or "{}").get("url") == URL + "8":
                ciphertext += b"x" * BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
            return metadata, ciphertext

    monkeypatch.setitem(envelope._ciphers, "factory", OversizeCipher())
    monkeypatch.setattr(
        pr_metrics,
        "derive",
        lambda *_args, **_kwargs: {pr_key(URL + "8"): wanted[pr_key(URL + "8")]},
    )
    with pytest.raises(BetaValueTooLargeError, match="envelope"):
        refresh(runtime, entity)
    assert runtime.beta.list_docs(project, "merged_prs").items == previous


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
    [sealed] = envelope.seal_envelopes(
        0, [payload], max_stored_bytes=BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES, domain="factory"
    )
    assert len(sealed) < BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES - 4_096
    assert runtime.beta.put_doc(project, "merged_prs", pr_key(payload["url"]), payload)
    assert runtime.beta.get_doc(project, "merged_prs", pr_key(payload["url"])).payload == payload


def test_record_keeps_existing_counts_and_validates_the_whole_batch(
    runtime: FactoryRuntime, project: str, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = kinds.DOC_KINDS["line_stats"]
    assert original.cap == 5_000
    monkeypatch.setitem(kinds.DOC_KINDS, "line_stats", replace(original, cap=2))
    get_docs, put_doc = runtime.beta.get_docs, runtime.beta.put_doc
    read_keys: list[list[str]] = []

    def read_batch(project_id: str, kind: str, keys: list[str]) -> Any:
        read_keys.append(keys)
        return get_docs(project_id, kind, keys)

    second = {**COUNTS, "sha": "d" * 40}
    batch = {"stats": [COUNTS, {**COUNTS, "added": 4}, second]}
    runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
    assert _project(runtime, project) is not None
    with recorded_statements(engines=[runtime.beta._engine]) as closed_statements:
        with pytest.raises(BetaStoreError, match="Factory is off"):
            record(runtime, project, batch)
    assert closed_statements == []
    runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
    assert _project(runtime, project) is not None
    attempted: list[str] = []

    def refuse_second(*args: Any, **kwargs: Any) -> bool:
        attempted.append(args[2])
        assert kwargs["insert_only"] is True
        assert kwargs["lease"].name == f"pr-metrics:{project}"
        if args[2] == second["sha"]:
            raise BetaRateLimitError("second record refused", retry_after_seconds=5)
        return put_doc(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.beta, "get_docs", read_batch)
        patch.setattr(runtime.beta, "put_doc", refuse_second)
        with recorded_statements(engines=[runtime.beta._engine]) as statements:
            with pytest.raises(BetaRateLimitError, match="second record refused"):
                record(runtime, project, batch)
    assert attempted == [SHA, second["sha"]]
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


@pytest.mark.parametrize(
    "change",
    [
        {"sha": "a" * 39},
        {"sha": "A" * 40},
        {"sha": "g" * 40},
        {"added": -1},
        {"files": True},
        {"removed": "1"},
        {"raw_added": 1},
        {"raw_removed": 0},
        {"files": 2**63},
        {"unknown": 1},
    ],
)
def test_line_stats_reject_invalid_shas_counts_and_fields(
    change: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        RecordLineStats.model_validate({"stats": [{**COUNTS, **change}]})


@pytest.mark.parametrize("stats", [[], [COUNTS] * 51])
def test_line_stats_bound_the_input_batch(stats: list[dict[str, Any]]) -> None:
    with pytest.raises(ValidationError):
        RecordLineStats.model_validate({"stats": stats})


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"v": 2}, pr_key(URL)),
        ({"ticket_ids": ["bad"]}, pr_key(URL)),
        pytest.param(
            {"ticket_ids": ["b" * 32], "ticket_count": 0},
            pr_key(URL),
            id="sample-exceeds-count",
        ),
        pytest.param({}, "0" * 32, id="canonical-url-wrong-key"),
        pytest.param({"url": URL + "/files"}, pr_key(URL), id="noncanonical-url-canonical-key"),
    ],
)
def test_merged_pr_reader_rejects_invalid_payloads(change: dict[str, Any], key: str) -> None:
    doc = Doc(
        project_id="a" * 32,
        kind="merged_prs",
        key=key,
        payload={
            "v": 1,
            "url": URL,
            "merged_at": None,
            "session_id": None,
            "ticket_ids": [],
            "ticket_count": 0,
            **change,
        },
        updated_at=1,
        expires_day=None,
    )
    assert pr_metrics._merged_pr(doc) is None


def test_line_stats_reader_rejects_a_payload_sha() -> None:
    doc = Doc(
        project_id="a" * 32,
        kind="line_stats",
        key=SHA,
        payload={"v": 1, **COUNTS},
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
    name = f"pr-metrics:{project}"
    assert runtime.beta.acquire_lease(name, "other-server", 300) == {}
    with pytest.raises(BetaRateLimitError, match="already running"):
        refresh(runtime, _project(runtime, project))
    with pytest.raises(BetaRateLimitError, match="already running"):
        record(runtime, project, {"stats": [COUNTS]})
    runtime.beta.release_lease(name, "other-server", completed=True)
    assert refresh(runtime, _project(runtime, project))["complete"]
    assert runtime.beta.acquire_lease(name, "next-server", 300) == {}
    runtime.beta.release_lease(name, "next-server", completed=True)

    with workspace_scope(7):
        SqlAlchemyProjectStore(db_uri).create(project, "PR board", None)
        runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
        with pr_metrics._writer(runtime, project) as (_check, lease):
            assert runtime.beta.put_doc(project, "line_stats", SHA, {"v": 1}, lease=lease)
    assert runtime.beta.get_doc(project, "line_stats", SHA) is None
    assert runtime.beta.acquire_lease(name, "after-workspace-write", 300) == {}
    runtime.beta.release_lease(name, "after-workspace-write", completed=True)


def test_refresh_deadline_refuses_and_releases_its_lease(
    runtime: FactoryRuntime, project: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session(runtime, project)
    entity = _project(runtime, project)
    assert refresh(runtime, entity)["complete"] is True
    cached = runtime.beta.list_docs(project, "merged_prs").items
    _ticket(runtime, project, URL + "8")
    derive_rows = pr_metrics.derive

    def expire(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        wanted = derive_rows(*args, **kwargs)
        clock.now += 60
        return wanted

    monkeypatch.setattr(pr_metrics, "time", SimpleNamespace(monotonic=clock, time=clock))
    monkeypatch.setattr(pr_metrics, "derive", expire)
    with pytest.raises(BetaRateLimitError, match="ran out of time"):
        refresh(runtime, entity)
    assert runtime.beta.list_docs(project, "merged_prs").items == cached
    marker = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
    assert marker is not None and marker.payload["complete"] is False
    name = f"pr-metrics:{project}"
    assert runtime.beta.acquire_lease(name, "after-deadline", 300) == {}
    runtime.beta.release_lease(name, "after-deadline", completed=True)


@pytest.mark.parametrize("takeover", ["record", "pending", "delete", "row", "complete"])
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
                clock.now += 301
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

    def payload(url: str) -> dict[str, Any]:
        return {
            "v": 1,
            "url": url,
            "merged_at": None,
            "session_id": None,
            "ticket_ids": [],
            "ticket_count": 0,
        }

    old, late, winner = URL, URL + "8", URL + "9"
    runtime.beta.put_doc(project, "merged_prs", pr_key(old), payload(old))
    original_put, original_delete = runtime.beta.put_doc, runtime.beta.delete_doc_by_raw_key
    interrupted, winner_running = False, False
    winner_marker: dict[str, Any] = {}

    def derive_rows(*_args: Any, **_kwargs: Any) -> dict[str, dict[str, Any]]:
        url = winner if winner_running else late
        return {pr_key(url): payload(url)}

    def interrupt() -> None:
        nonlocal interrupted, winner_running, winner_marker
        interrupted, winner_running = True, True
        clock.now += 301
        winner_marker = refresh(runtime, entity)
        winner_running = False

    def put_doc(*args: Any, **kwargs: Any) -> Any:
        kind, value = args[1], args[3]
        phase = "row" if kind == "merged_prs" else ("complete" if value["complete"] else "pending")
        if not interrupted and takeover == phase:
            interrupt()
        return original_put(*args, **kwargs)

    def delete_doc(*args: Any, **kwargs: Any) -> Any:
        if not interrupted and takeover == "delete":
            interrupt()
        return original_delete(*args, **kwargs)

    monkeypatch.setattr(pr_metrics, "derive", derive_rows)
    monkeypatch.setattr(runtime.beta, "put_doc", put_doc)
    monkeypatch.setattr(runtime.beta, "delete_doc_by_raw_key", delete_doc)
    with pytest.raises(BetaRateLimitError, match="lease"):
        refresh(runtime, entity)
    assert interrupted and winner_marker["complete"] is True
    docs = runtime.beta.list_docs(project, "merged_prs").items
    assert [(doc.key, doc.payload) for doc in docs] == [(pr_key(winner), payload(winner))]
    assert runtime.beta.get_doc(project, "merged_prs_refresh", "refresh").payload == winner_marker


def test_a_refresh_reads_all_event_pages_and_excludes_cancelled_tickets(
    runtime: FactoryRuntime, project: str, db_uri: str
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
    events = pr_metrics._ticket_events(runtime, project, ticket, pr_metrics.EVENT_MAX)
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
    items = derive(runtime, entity)
    assert set(items) == {pr_key(URL)}
    assert items[pr_key(URL)]["merged_at"] == 101
