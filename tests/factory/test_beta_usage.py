"""Guards countable Factory writes, enumerated payloads, debug mirrors and loss reporting."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory import identities, sign_off_actions, tickets
from omnigent.factory.access import FactoryCaller, agent_caller
from omnigent.factory.agent_rules import agent_owner
from omnigent.factory.beta import usage
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore, day_of
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.stage_edits import StageEdit, set_stages
from omnigent.factory.stages import Stage
from omnigent.factory.work_rules import default_work_rules, work_rules_fingerprint
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from tests._helpers.session import bundle_files
from tests._helpers.statements import recorded_statements
from tests.debug_log_helpers import capture_debug_rows
from tests.factory._beta_helpers import FakeClock, opt_in_runtime


@pytest.fixture
def service(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore, clock: FakeClock
) -> Iterator[Any]:
    clock.now = time.time()
    with opt_in_runtime(db_uri, project, store) as factory:
        yield factory, FactoryCaller(None, factory.project(project), LEVEL_MANAGE)


def _events(factory: FactoryRuntime, project: str) -> list[dict[str, Any]]:
    delivery = factory._stores.get("usage_delivery")
    if delivery is not None:
        assert delivery.flush()
    today = day_of(time.time())
    return [
        event.payload
        for event in factory.beta.read_events(
            project, "usage", first_day=today - 1, last_day=today
        ).items
    ]


def test_ticket_writes_count_committed_changes_asks_and_comments(service: Any) -> None:
    factory, owner = service
    other = tickets.create_ticket(factory, owner, title="Related private title")
    filed = tickets.create_ticket(
        factory, owner, title="Private ticket title", description="Private ticket description"
    )
    tickets.update_ticket(
        factory,
        owner,
        filed["id"],
        stage_id="in_progress",
        title="Changed private title",
        description="Changed private description",
        related_ids=[other["id"]],
        add_labels=[{"key": "needs-human", "value": "Private question"}],
        comment="Private update comment",
    )
    for audience in ("human", "agents"):
        tickets.comment_on_ticket(
            factory, owner, filed["id"], text="Private comment text", audience=audience
        )
    before = _events(factory, owner.project.id)
    # Reads, unchanged edits and refused writes add no usage.
    tickets.update_ticket(factory, owner, filed["id"], title="Changed private title")
    tickets.update_ticket(factory, owner, filed["id"])
    with pytest.raises(OmnigentError, match="Ticket not found"):
        tickets.update_ticket(factory, owner, "f" * 32, title="Missing private title")
    assert _events(factory, owner.project.id) == before
    events = [event for event in before if event["subject_id"] == filed["id"]]
    assert sorted([(event["name"], event["props"]) for event in events], key=repr) == [
        ("ticket.asked", {"reason": "question"}),
        ("ticket.commented", {"audience": "agents"}),
        ("ticket.commented", {"audience": "human"}),
        ("ticket.commented", {"audience": "human"}),
        ("ticket.filed", {}),
        ("ticket.updated", {"changes": ["description", "labels", "related", "stage", "title"]}),
    ]
    assert all(event["user_id"] is None and event["session_id"] is None for event in events)
    assert "Private" not in json.dumps(before) and "private" not in json.dumps(before)
    result = usage.telemetry(factory.beta, owner.project.id)
    assert result["counts"] == {
        "ticket.filed": 2,
        "ticket.updated": 1,
        "ticket.asked": 1,
        "ticket.commented": 3,
    }
    assert result["by_day"][-1]["ticket_changes"] == dict.fromkeys(
        ("description", "labels", "related", "stage", "title"), 1
    )
    for update, activity_kinds, expected in (
        (
            {"comment": "Private comment-only update", "audience": "agents"},
            ["comment"],
            [("ticket.commented", {"audience": "agents"})],
        ),
        (
            {"comment": "Private move comment", "stage_id": "in_progress"},
            ["updated", "comment"],
            [
                ("ticket.commented", {"audience": "human"}),
                ("ticket.updated", {"changes": ["stage"]}),
            ],
        ),
        (
            {
                "comment": "Private ask comment",
                "add_labels": [{"key": "needs-human", "value": "Private question"}],
            },
            ["updated", "comment", "ask"],
            [
                ("ticket.asked", {"reason": "question"}),
                ("ticket.commented", {"audience": "human"}),
                ("ticket.updated", {"changes": ["labels"]}),
            ],
        ),
        (
            {"add_labels": [{"key": "needs-human", "value": "Private question"}]},
            ["updated", "ask"],
            [
                ("ticket.asked", {"reason": "question"}),
                ("ticket.updated", {"changes": ["labels"]}),
            ],
        ),
    ):
        filed = tickets.create_ticket(factory, owner, title="Private scenario title")
        tickets.update_ticket(factory, owner, filed["id"], **update)
        activity = tickets.list_events(factory, owner, filed["id"])["data"]
        assert [event["kind"] for event in activity[1:]] == activity_kinds
        events = [
            event
            for event in _events(factory, owner.project.id)
            if event["subject_id"] == filed["id"] and event["name"] != "ticket.filed"
        ]
        assert sorted([(event["name"], event["props"]) for event in events], key=repr) == expected
        assert "Private" not in json.dumps(events)
    filed = tickets.create_ticket(
        factory,
        owner,
        title="Private creation ask",
        labels=[{"key": "needs-human", "value": "Private question"}],
    )
    activity = tickets.list_events(factory, owner, filed["id"])["data"]
    assert [event["kind"] for event in activity] == ["created", "ask"]
    events = [
        event for event in _events(factory, owner.project.id) if event["subject_id"] == filed["id"]
    ]
    assert sorted([(event["name"], event["props"]) for event in events], key=repr) == [
        ("ticket.asked", {"reason": "question"}),
        ("ticket.filed", {}),
    ]
    assert "Private" not in json.dumps(events)
    for session_id in (None, "a" * 32):
        caller = replace(owner, user_id="person@example.test", source_session_id=session_id)
        before = _events(factory, owner.project.id)
        tickets.comment_on_ticket(
            factory, caller, filed["id"], text="Private attributed comment", audience="agents"
        )
        events = _events(factory, owner.project.id)
        [commented] = [event for event in events if event not in before]
        assert commented["name"] == "ticket.commented"
        assert commented["user_id"] == (None if session_id else "person@example.test")
        assert commented["session_id"] == session_id


def test_stage_moves_log_the_outcome_a_ticket_reached(service: Any) -> None:
    factory, owner = service
    project = owner.project.id
    ends = {"done": "done", "shipped": "done", "cancelled": "cancelled"}
    set_stages(
        factory,
        owner,
        StageEdit(
            stages=[
                Stage(id="open", name="Open", is_complete=False, outcome=None),
                *(
                    Stage(id=stage, name=stage.title(), is_complete=True, outcome=outcome)
                    for stage, outcome in ends.items()
                ),
            ],
            moves={"in_progress": "open", "review": "open"},
        ),
    )
    owner = replace(owner, project=factory.project(project))
    filed = tickets.create_ticket(factory, owner, title="Private title")
    # Filing straight into an end stage finishes nothing, so it logs no outcome.
    tickets.create_ticket(factory, owner, title="Private import", stage_id="done")
    # Usage is delivered on a worker thread, so wait for each event before the next write.
    _events(factory, project)
    with capture_debug_rows("server") as rows:
        for stage in ("done", "shipped", "open", "cancelled", "done"):
            tickets.update_ticket(factory, owner, filed["id"], stage_id=stage)
            _events(factory, project)
        tickets.update_ticket(factory, owner, filed["id"], title="Private new title")
        events = _events(factory, project)
    mirrors = [row["attributes"] for row in rows if row.get("event_name") == "factory_usage"]
    outcomes = ["done", None, "reopened", "cancelled", "done", None]
    assert [attrs.get("outcome") for attrs in mirrors] == outcomes
    assert {attrs["subject_id"] for attrs in mirrors} == {filed["id"]}
    stored = [
        event["props"].get("outcome") for event in events if event["name"] == "ticket.updated"
    ]
    assert sorted(stored, key=str) == sorted(outcomes, key=str)
    assert not any(
        "outcome" in event["props"] for event in events if event["name"] == "ticket.filed"
    )


@pytest.mark.parametrize("custom", [False, True], ids=["builtin", "custom"])
def test_sign_offs_count_approvals_and_withdrawals_without_names(
    service: Any, custom: bool
) -> None:
    factory, owner = service
    rules = default_work_rules().document()
    rules["approvals"] = [{"name": "Private approval name", "when": [{}]}]
    if not custom:
        rules["approvals"][0].update(key="risk-ok", name="Risk approval")
    project = factory.settings.update(
        owner.project.id,
        actor_user_id=None,
        changes={"work_rules": rules},
        expected_config=f'"{work_rules_fingerprint(factory_settings(owner.project.config))}"',
    )
    owner = replace(owner, project=project)
    filed = tickets.create_ticket(factory, owner, title="Private title")
    for withdraw in (False, True):
        view = sign_off_actions.get_sign_offs(factory, owner, filed["id"])
        sign_off_actions.approve_sign_off(
            factory,
            owner,
            filed["id"],
            id=view["approvals"][0]["id"],
            snapshot=view["snapshot"],
            withdraw=withdraw,
        )
    events = _events(factory, owner.project.id)
    approvals = [event for event in events if event["name"] == "ticket.approved"]
    assert len(approvals) == 2
    for action in ("approve", "withdraw"):
        assert (
            sum(
                event["subject_id"] == filed["id"]
                and event["props"] == {"action": action, "kind": "custom" if custom else "builtin"}
                for event in approvals
            )
            == 1
        )
    assert "Private" not in json.dumps(events)


def test_role_writes_count_once_and_keep_only_field_names(
    service: Any, db_uri: str, tmp_path: Path
) -> None:
    factory, owner = service
    role = identities.create_identity(
        factory, owner, name="Private role name", instructions="Private instructions"
    )
    identities.update_identity(
        factory,
        owner,
        role["id"],
        name="Private replacement name",
        instructions="Private replacement instructions",
        session_overrides={"model": "private-model", "effort": "high"},
    )
    before = _events(factory, owner.project.id)
    identities.update_identity(factory, owner, role["id"])
    identities.update_identity(factory, owner, role["id"], name="Private replacement name")
    assert _events(factory, owner.project.id) == before
    cleared = identities.update_identity(factory, owner, role["id"], session_overrides={})
    assert cleared["session_overrides"] == {}
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    factory.agent_store = SqlAlchemyAgentStore(db_uri)
    factory.agent_cache = AgentCache(artifacts, tmp_path / "cache")
    agent_id = uuid.uuid4().hex
    location = f"{agent_id}/bundle"
    spec = (
        b"spec_version: 1\nname: replacement-agent\n"
        b"executor:\n  config:\n    harness: claude-native\n"
    )
    artifacts.put(location, bundle_files({"config.yaml": spec}))
    factory.agent_store.create_project_agent(
        agent_id,
        "replacement-agent",
        location,
        owner=agent_owner(owner.project),
        project_id=owner.project.id,
    )
    changed = identities.update_identity(factory, owner, role["id"], agent_id=agent_id)
    assert changed["agent_id"] == agent_id
    before = _events(factory, owner.project.id)
    identities.update_identity(factory, owner, role["id"], agent_id=str(uuid.UUID(agent_id)))
    assert _events(factory, owner.project.id) == before
    with pytest.raises(OmnigentError, match="person"):
        identities.delete_identity(factory, replace(owner, source_session_id="a" * 32), role["id"])
    identities.delete_identity(factory, owner, role["id"])
    events = _events(factory, owner.project.id)
    assert sorted(
        [(event["name"], event["subject_id"], event["props"]) for event in events], key=repr
    ) == [
        ("role.created", role["id"], {}),
        ("role.deleted", role["id"], {}),
        ("role.updated", role["id"], {"fields": ["agent_id"]}),
        ("role.updated", role["id"], {"fields": ["effort", "instructions", "model", "name"]}),
        ("role.updated", role["id"], {"fields": ["effort", "model"]}),
    ]
    assert "Private" not in json.dumps(events) and "private" not in json.dumps(events)
    assert agent_id not in json.dumps([event["props"] for event in events])


@pytest.mark.parametrize(
    "name,props,expected",
    [
        (
            "ticket.updated",
            {"changes": ["stage", "private title", "stage"]},
            {"changes": ["stage"]},
        ),
        ("role.updated", {"fields": ["name", "private instructions"]}, {"fields": ["name"]}),
        ("ticket.asked", {"reason": "private question"}, {}),
        ("ticket.approved", {"action": "private action", "kind": "private kind"}, {}),
        ("ticket.commented", {"audience": "private comment"}, {}),
        ("ticket.updated", {"outcome": "private outcome"}, {}),
        ("pr.merged", {"pr_key": "b" * 32, "merged_at": 1}, {"pr_key": "b" * 32, "merged_at": 1}),
        ("pr.merged", {"pr_key": "private branch", "merged_at": True}, {}),
    ],
)
def test_usage_and_debug_mirror_share_the_text_allowlist(
    service: Any, name: str, props: dict[str, Any], expected: dict[str, Any]
) -> None:
    factory, owner = service
    record = factory.record_usage if name == "role.updated" else factory.queue_usage
    with capture_debug_rows("server") as rows:
        record(
            name,
            project_id=owner.project.id,
            subject_id="a" * 32,
            session_id="a" * 32,
            author="private author",
            props={
                **props,
                "title": "private title",
                "description": "private description",
                "text": "private comment",
            },
        )
        events = _events(factory, owner.project.id)
    assert len(events) == 1 and events[0]["props"] == expected
    assert events[0]["session_id"] == "a" * 32
    mirrors = [row for row in rows if row.get("event_name") == "factory_usage"]
    assert len(mirrors) == 1
    attrs = mirrors[0]["attributes"]
    assert attrs["project_id"] == owner.project.id
    assert attrs["event"] == name and attrs["subject_id"] == "a" * 32
    for key, value in expected.items():
        assert attrs[key] == str(value)
    assert "author" not in attrs and "private" not in json.dumps(mirrors)
    assert "session.started" in usage.EVENT_PROPERTIES
    assert not {"message.sent", "board.read"} & usage.EVENT_PROPERTIES.keys()


@pytest.mark.parametrize(
    "author,labels",
    [
        ("person", None),
        ("agent", {}),
        ("lead", {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}),
        ("role", {PROJECT_IDENTITY_LABEL_KEY: "b" * 32}),
    ],
)
def test_debug_mirror_names_the_author_without_storing_it(
    service: Any, author: str, labels: dict[str, str] | None
) -> None:
    factory, caller = service
    project = caller.project
    if labels is not None:
        session = factory.conversation_store.create_conversation(
            project_id=project.id, labels=labels
        )
        caller = agent_caller(factory, project, session.id, None)
    with capture_debug_rows("server") as rows:
        filed = tickets.create_ticket(factory, caller, title="Private title")
        [event] = _events(factory, project.id)
    [mirror] = [row for row in rows if row.get("event_name") == "factory_usage"]
    assert mirror["attributes"]["event"] == "ticket.filed"
    assert mirror["attributes"]["subject_id"] == filed["id"]
    assert mirror["attributes"]["author"] == author
    assert event["session_id"] == caller.source_session_id
    assert event["props"] == {} and "author" not in event


@pytest.mark.parametrize("refusal", ["disabled", "expired", "duplicate", "invalid_id"])
def test_unstored_usage_has_no_debug_mirror(service: Any, refusal: str) -> None:
    factory, owner = service
    if refusal == "disabled":
        project = factory.settings.update(
            owner.project.id, actor_user_id=None, changes={"enabled": False}
        )
        factory.refresh_project_gate(owner.project.id, project)
    options = {
        "created_at": int(time.time()),
        **{
            "expired": {"created_at": 0},
            "duplicate": {"event_id": "b" * 32},
            "invalid_id": {"event_id": "invalid"},
        }.get(refusal, {}),
    }
    if refusal == "duplicate":
        factory.record_usage("ticket.filed", project_id=owner.project.id, **options)
    with capture_debug_rows("server") as rows:
        with recorded_statements(engines=[factory.beta._engine]) as statements:
            factory.record_usage("ticket.filed", project_id=owner.project.id, **options)
            if refusal == "disabled":
                factory.queue_usage("ticket.filed", project_id=owner.project.id)
                assert factory._stores["usage_delivery"].flush()
        events = _events(factory, owner.project.id)
    if refusal == "disabled":
        assert statements == []
    assert len(events) == (1 if refusal == "duplicate" else 0)
    assert not [row for row in rows if row.get("event_name") == "factory_usage"]
