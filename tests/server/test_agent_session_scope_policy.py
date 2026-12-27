"""Session scope decision tables, without running tools or a session runner."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.requests import HTTPConnection

from omnigent.errors import OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.agent_session_scope import _MAX_LINEAGE, AgentSessionScope
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._agent_origin import MAX_RUNNER_SESSIONS
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY


@pytest.fixture
def policy():
    sessions = {}

    def session(name, project=None, runner=None, parent=None, started=None):
        row = SimpleNamespace(
            id=f"{len(sessions) + 1:032x}",
            project_id=project,
            archived=False,
            title="Session",
            runner_id=token_bound_runner_id(runner) if runner else None,
            parent_conversation_id=parent,
            labels={CREATED_BY_SESSION_LABEL_KEY: started} if started else {},
        )
        sessions[name] = row
        return row

    source = session("source", "P", "mixed")
    session("peer", "P")
    session("foreign", "Q")
    session("unfiled")
    session("started_foreign", "Q", started=source.id)
    session("started_unfiled", started=source.id)
    session("hosted_foreign", "Q", "mixed")
    session("hosted_unfiled", runner="mixed")
    session("single", "P", "single")
    session("unfiled_source", runner="unfiled")
    session("broken", "P", parent="f" * 32)
    session("broken_source", "P", "broken", parent="f" * 32)
    session("broken_peer", "P", "broken")
    for index in range(MAX_RUNNER_SESSIONS + 1):
        session(f"overflow_{index}", "P", "overflow")
    store = Mock(spec=ConversationStore)

    def get(value, *, label_keys):
        assert label_keys in (
            (CREATED_BY_SESSION_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY, _TURN_LEVEL_CAP_LABEL),
            (_TURN_LEVEL_CAP_LABEL,),
            (),
            (CLOSED_LABEL_KEY, SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY),
            (
                _TURN_LEVEL_CAP_LABEL,
                CLOSED_LABEL_KEY,
                SIDE_CHAT_LABEL_KEY,
                SIDE_CHAT_SOURCE_LABEL_KEY,
            ),
        )
        row = next((row for row in sessions.values() if row.id == value), None)
        return (
            SimpleNamespace(
                **{
                    **vars(row),
                    "labels": {
                        key: value for key, value in row.labels.items() if key in label_keys
                    },
                }
            )
            if row
            else None
        )

    def listed(runner, *, limit, label_keys):
        assert label_keys == ()
        return [row for row in sessions.values() if row.runner_id == runner][:limit]

    store.get_conversation.side_effect = get
    store.list_conversations_by_runner_id.side_effect = listed
    scope = AgentSessionScope(store, permission_store=None, auth_provider=None)
    app = SimpleNamespace(
        state=SimpleNamespace(
            feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
            runner_tunnel_tokens=None,
        )
    )

    def connection(actor):
        app.state.runner_tunnel_tokens = {"mixed"} if actor == "allowed" else None
        headers = {}
        if actor != "person":
            runner = {
                "named": "mixed",
                "named_unfiled": "unfiled",
                "named_broken": "broken",
                "allowed": "mixed",
            }.get(actor, actor)
            headers[RUNNER_TUNNEL_TOKEN_HEADER] = runner
        named = {
            "named": "source",
            "named_unfiled": "unfiled_source",
            "named_broken": "broken_source",
        }
        if actor in named:
            headers[ORCHESTRATION_SOURCE_HEADER] = sessions[named[actor]].id
        if actor == "invalid_named":
            headers[ORCHESTRATION_SOURCE_HEADER] = "e" * 32
        return HTTPConnection(
            {
                "type": "http",
                "app": app,
                "client": ("127.0.0.1", 1),
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            }
        )

    return scope, sessions, store, connection, session


# Each tuple contains the independent expected read/change/own-session decisions.
@pytest.mark.parametrize(
    "actor,target,expected",
    [
        ("named", "source", (200, 200, 200)),
        ("named", "peer", (200, 200, 403)),
        ("named", "foreign", (404, 404, 404)),
        ("named", "started_foreign", (200, 403, 403)),
        ("named", "unfiled", (404, 404, 404)),
        ("named", "started_unfiled", (200, 403, 403)),
        ("named", "hosted_foreign", (404, 404, 404)),
        ("named", "hosted_unfiled", (404, 404, 404)),
        ("named", "broken", (404, 404, 404)),
        ("mixed", "source", (200, 200, 200)),
        ("allowed", "source", (200, 200, 200)),
        ("allowed", "single", (404, 404, 404)),
        ("allowed", "started_foreign", (404, 404, 404)),
        ("mixed", "hosted_foreign", (200, 200, 200)),
        ("mixed", "hosted_unfiled", (200, 200, 200)),
        ("single", "peer", (200, 200, 403)),
        ("mixed", "peer", (404, 404, 404)),
        ("single", "foreign", (404, 404, 404)),
        ("single", "unfiled", (404, 404, 404)),
        ("mixed", "started_foreign", (200, 403, 403)),
        ("single", "started_foreign", (404, 404, 404)),
        ("overflow", "overflow_0", (200, 200, 200)),
        ("overflow", "peer", (404, 404, 404)),
        ("overflow", "unfiled", (200, 403, 403)),
        ("broken", "broken_source", (200, 200, 200)),
        ("broken", "broken_peer", (200, 200, 200)),
        ("broken", "unfiled", (404, 404, 404)),
        ("named_broken", "broken_source", (200, 200, 200)),
        ("named_broken", "broken_peer", (404, 404, 404)),
        ("named_broken", "unfiled", (404, 404, 404)),
        ("unknown", "peer", (404, 404, 404)),
        ("unknown", "started_foreign", (404, 404, 404)),
        ("unknown", "unfiled", (200, 403, 403)),
        ("invalid_named", "peer", (404, 404, 404)),
        ("invalid_named", "unfiled", (200, 403, 403)),
        ("named_unfiled", "foreign", (200, 200, 200)),
        ("unfiled", "foreign", (200, 200, 200)),
        ("person", "foreign", (200, 200, 200)),
    ],
)
@pytest.mark.parametrize("operation,index", [("read", 0), ("change", 1), ("own", 2)])
def test_operation_table(policy, actor, target, expected, operation, index):
    scope, sessions, _, connection, _ = policy
    try:
        scope.require(connection(actor), sessions[target].id, operation)
        status = 200
    except OmnigentError as exc:
        status = exc.http_status
    assert status == expected[index]


def test_permission_parent_reads_use_an_empty_label_projection(policy, monkeypatch):
    scope, sessions, store, connection, create = policy
    child = create("child", "P", parent=sessions["peer"].id)
    permissions = Mock()
    permissions.is_admin.return_value = False
    permissions.check_access.return_value = True
    scope._permission_store = permissions
    monkeypatch.setattr(
        scope, "_calling_sessions", lambda connection, cache, **_: [sessions["source"]]
    )
    scope.require(connection("named"), child.id)
    store.get_conversation.assert_any_call(sessions["peer"].id, label_keys=())
    assert all(
        call.kwargs.get("label_keys") is not None for call in store.get_conversation.call_args_list
    )


@pytest.mark.parametrize("shape", ["allowed", "foreign", "overflow", "cycle"])
def test_subtree_mutation_checks_every_node_with_a_bounded_walk(policy, monkeypatch, shape):
    from omnigent.server import agent_session_scope

    scope, sessions, store, connection, create = policy
    monkeypatch.setattr(agent_session_scope, "_MAX_MUTATION_SUBTREE", 3)
    root = sessions["peer"]
    child = create("child", "P", parent=root.id)
    grandchild = create("grandchild", "Q" if shape == "foreign" else "P", parent=child.id)
    tree = {root.id: [child.id], child.id: [grandchild.id]}
    if shape == "overflow":
        tree[root.id] = [child.id, grandchild.id, create("extra", "P").id]
    elif shape == "cycle":
        tree[child.id] = [root.id]
    queried = []

    def children(parent_id, *, limit):
        queried.append(parent_id)
        assert 1 <= limit <= 3
        return [(child_id, 1) for child_id in tree.get(parent_id, [])][:limit]

    store.list_child_conversation_ids_page.side_effect = children
    try:
        scope.require_subtree(connection("named"), root.id)
        status = 200
    except OmnigentError as exc:
        status = exc.http_status
    assert status == {"allowed": 200, "foreign": 404, "overflow": 403, "cycle": 403}[shape]
    assert len(queried) <= 3
    if shape == "allowed":
        assert queried == [root.id, child.id, grandchild.id]
    queried.clear()
    for actor in ("person", "named_unfiled"):
        scope.require_subtree(connection(actor), root.id)
    assert queried == []


@pytest.mark.parametrize(
    "actor,target,status",
    [
        ("named", None, 403),
        ("unknown", None, 403),
        ("named_broken", None, 403),
        ("named_unfiled", None, 200),
        ("person", None, 200),
        ("named", "peer", 200),
        ("named", "foreign", 404),
        ("named_unfiled", "missing", 200),
        ("named", "missing", 404),
        ("unknown", "missing", 404),
    ],
)
def test_automation_targets_keep_the_callers_scope(policy, actor, target, status):
    scope, sessions, _, connection, _ = policy
    try:
        target_id = "f" * 32 if target == "missing" else sessions[target].id if target else None
        scope.require_automation(connection(actor), target_id)
        actual = 200
    except OmnigentError as exc:
        actual = exc.http_status
    assert actual == status


@pytest.mark.parametrize(
    "actor,parent,requested,explicit,result",
    [
        ("named", None, None, False, "P"),
        ("named", None, "P", True, "P"),
        ("named", None, "Q", True, 403),
        ("named", None, None, True, 403),
        ("named", "source", None, False, "P"),
        ("named", "peer", None, False, "P"),
        ("named", "foreign", None, False, 404),
        ("named", "started_foreign", None, False, 403),
        ("named", "unfiled", None, False, 404),
        ("named", "broken", None, False, 404),
        ("single", None, None, False, "P"),
        ("mixed", None, None, False, 403),
        ("mixed", "hosted_foreign", None, False, "Q"),
        ("mixed", "hosted_unfiled", None, False, None),
        ("mixed", "hosted_unfiled", "P", True, 403),
        ("overflow", None, None, False, 403),
        ("overflow", "overflow_0", None, False, "P"),
        ("broken", None, None, False, 403),
        ("named_broken", None, None, False, 403),
        ("named_broken", "broken_source", None, False, 403),
        ("unknown", None, None, False, 403),
        ("invalid_named", None, None, False, 403),
        ("unknown", "foreign", "Q", True, 404),
        ("named_broken", "foreign", "Q", True, 404),
        ("named_unfiled", None, "Q", True, "Q"),
        ("unfiled", None, "Q", True, "Q"),
        ("named_unfiled", "foreign", None, False, "Q"),
        ("unfiled", "foreign", None, True, 403),
        ("person", "foreign", None, True, None),
    ],
)
def test_creation_table(policy, actor, parent, requested, explicit, result):
    scope, sessions, _, connection, _ = policy
    try:
        actual = scope.project_for_create(
            connection(actor), sessions[parent].id if parent else None, requested, explicit
        )
    except OmnigentError as exc:
        actual = exc.http_status
    assert actual == result


@pytest.mark.parametrize("shape", ["missing", "cycle", "truncated"])
def test_unresolved_ancestry_is_bounded(policy, shape):
    scope, _sessions, store, connection, session = policy
    target = session("target")
    if shape == "missing":
        target.parent_conversation_id = "e" * 32
    elif shape == "cycle":
        target.parent_conversation_id = target.id
    else:
        node = target
        for index in range(_MAX_LINEAGE):
            parent = session(f"ancestor_{index}")
            node.parent_conversation_id = parent.id
            node = parent
    assert not scope.ordinary_fork(connection("named"), target)
    assert store.get_conversation.call_count <= _MAX_LINEAGE + 3
    store.get_conversation.reset_mock()
    with pytest.raises(OmnigentError) as error:
        scope.require(connection("named"), target.id, "read")
    assert error.value.http_status == 404
    assert store.get_conversation.call_count <= _MAX_LINEAGE + 3


def test_hosted_target_does_not_enumerate_runner_origins(policy):
    scope, sessions, store, connection, _ = policy
    store.list_conversations_by_runner_id.side_effect = AssertionError("must check target first")
    scope.require(connection("overflow"), sessions["overflow_0"].id, "own")


@pytest.mark.parametrize("check", ["create", "placement"])
async def test_an_ordinary_check_verifies_its_origin_and_reads_each_session_once(policy, check):
    """Naming another ordinary project costs no second lookup of the caller or the target."""
    import json
    from collections import Counter

    from starlette.requests import Request

    scope, sessions, store, connection, create = policy
    scope._projects = Mock()
    scope._projects.get_for_access.side_effect = lambda ids: {
        project_id: SimpleNamespace(config={}) for project_id in ids
    }
    caller = connection("named")
    if check == "create":
        # A session under the caller itself, filed in another ordinary project.
        assert scope.project_for_create(caller, sessions["source"].id, "Q", True) == "Q"
    else:
        child = create("child", parent=sessions["peer"].id)
        state = dict(caller.scope)
        state.update(
            method="PATCH",
            path=f"/v1/sessions/{child.id}",
            query_string=b"",
            path_params={"session_id": child.id},
        )

        async def receive():
            return {"type": "http.request", "body": json.dumps({"project_id": "Q"}).encode()}

        await scope.dependency()(Request(state, receive))
    reads = Counter(
        (call.args[0], call.kwargs["label_keys"]) for call in store.get_conversation.call_args_list
    )
    assert set(reads.values()) == {1}, reads


def test_factory_off_never_reads_storage(policy):
    scope, sessions, store, connection, _ = policy
    caller = connection("named")
    caller.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    for operation in ("read", "change", "own"):
        scope.require(caller, sessions["foreign"].id, operation)
    assert scope.project_for_create(caller, None, "Q", True) == "Q"
    assert scope.hidden_ids(caller, list(sessions.values())) == set()
    store.get_conversation.assert_not_called()
    store.list_conversations_by_runner_id.assert_not_called()


@pytest.mark.parametrize(
    "path,method,body,expected",
    [
        ("/items", "GET", {}, "read"),
        ("/mcp", "POST", {}, "own"),
        ("/mcp/pi-ask", "POST", {}, "own"),
        ("/policies/evaluate", "POST", {}, "own"),
        ("/hooks/route-turn", "POST", {}, "own"),
        ("/recovery/admit", "POST", {}, "own"),
        ("/new-operation", "POST", {}, "change"),
        ("/browser/action_request", "POST", {"action": "snapshot"}, "read"),
        ("/browser/action_request", "POST", {"action": "screenshot"}, "read"),
        ("/browser/action_request", "POST", {"action": "click"}, "change"),
        ("/browser/action_request", "POST", {"action": []}, "change"),
        ("/browser/action_request", "POST", {"action": {}}, "change"),
        ("/workspace/service/ReadFile", "POST", {}, "read"),
        ("/workspace/service/UnknownMethod", "POST", {}, "change"),
        ("/terminal", "WEBSOCKET", {"read_only": "true"}, "read"),
        ("/terminal", "WEBSOCKET", {"read_only": "false"}, "change"),
    ],
)
async def test_route_classification(policy, path, method, body, expected, monkeypatch):
    import json

    from starlette.requests import Request

    scope, sessions, _, connection, _ = policy
    state = dict(connection("named").scope)
    state.update(
        method=method,
        path=f"/v1/sessions/{sessions['source'].id}{path}",
        query_string=b"",
        path_params={"session_id": sessions["source"].id, "method": path.rsplit("/", 1)[-1]},
    )

    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode()}

    if method == "WEBSOCKET":
        state.update(type="websocket", query_string=f"read_only={body['read_only']}".encode())
        request = HTTPConnection(state)
    else:
        request = Request(state, receive)
    checked = Mock()
    monkeypatch.setattr(scope, "require", checked)
    await scope.dependency()(request)
    checked.assert_called_once_with(request, sessions["source"].id, expected)


@pytest.mark.parametrize("path", ["/mcp", "/mcp/pi-ask"])
@pytest.mark.parametrize(("target", "status"), [("source", 200), ("peer", 403)])
async def test_a_session_runs_tools_only_as_itself(policy, path, target, status):
    """A session can change a peer in its project, but can't run that peer's tools."""
    from starlette.requests import Request

    scope, sessions, _, connection, _ = policy
    session_id = sessions[target].id
    state = dict(connection("named").scope)
    state.update(
        method="POST",
        path=f"/v1/sessions/{session_id}{path}",
        query_string=b"",
        path_params={"session_id": session_id},
    )

    async def receive():
        return {"type": "http.request", "body": b"{}"}

    try:
        await scope.dependency()(Request(state, receive))
        answered = 200
    except OmnigentError as exc:
        answered = exc.http_status
    assert answered == status


@pytest.mark.parametrize(
    "actor,target,status,field",
    [
        (actor, target, status, field)
        for actor, target, status in (
            ("named", "source", 403),
            ("mixed", "source", 403),
            ("named_unfiled", "source", 403),
            ("unfiled", "source", 403),
            ("unknown", "source", 404),
            ("named", "foreign", 404),
            ("named", "unfiled", 404),
            ("named", "missing", 404),
        )
        for field in ("project_id", "nest_source_id", "runner_id")
    ]
    + [
        ("named", "source", 200, "confirmation"),
        ("mixed", "source", 200, "confirmation"),
        ("named", "peer", 403, "confirmation"),
        ("mixed", "source", 403, "different_runner"),
        ("mixed", "source", 403, "mixed_fields"),
        ("mixed", "source", 403, "uncapped_confirmation"),
    ],
)
async def test_filing_and_rebinding_are_refused_after_read_scope(
    policy, actor, target, status, field, monkeypatch
):
    import json
    import threading

    from starlette.requests import Request

    scope, sessions, store, connection, _ = policy
    loop_thread = threading.get_ident()
    get = store.get_conversation.side_effect
    own_target = scope._own_target

    def get_off_loop(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "Session storage ran on the event loop"
        return get(*args, **kwargs)

    def own_target_off_loop(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "Ownership checks ran on the event loop"
        return own_target(*args, **kwargs)

    store.get_conversation.side_effect = get_off_loop
    monkeypatch.setattr(scope, "_own_target", own_target_off_loop)
    target_id = sessions[target].id if target != "missing" else "e" * 32
    if field in {"confirmation", "different_runner", "mixed_fields", "uncapped_confirmation"}:
        sessions[target].runner_id = sessions["source"].runner_id
        if field != "uncapped_confirmation":
            sessions[target].labels[_TURN_LEVEL_CAP_LABEL] = "2"
        patch = {"runner_id": sessions[target].runner_id}
        if field == "different_runner":
            patch["runner_id"] = "runner_other"
        if field == "mixed_fields":
            patch["project_id"] = None
    else:
        patch = {field: None}
    state = dict(connection(actor).scope)
    state.update(
        method="PATCH",
        path=f"/v1/sessions/{target_id}",
        query_string=b"",
        path_params={"session_id": target_id},
    )

    async def receive():
        return {"type": "http.request", "body": json.dumps(patch).encode()}

    if status == 200:
        request = Request(state, receive)
        await scope.dependency()(request)
        assert request.scope["agent_runner_confirmation"] == (
            target_id,
            sessions[target].runner_id,
        )
    else:
        with pytest.raises(OmnigentError) as error:
            await scope.dependency()(Request(state, receive))
        assert error.value.http_status == status


def test_event_classification_uses_explicit_contract_examples(policy, monkeypatch):
    from omnigent.server.schemas import SessionEventInput

    scope, sessions, _, connection, _ = policy
    checked = Mock()
    monkeypatch.setattr(scope, "require", checked)
    caller = connection("named")
    for event_type, expected in [
        ("external_session_status", "own"),
        ("external_permission_mode_change", "own"),
        ("external_conversation_item", "own"),
        ("external_btw_dismiss", "own"),
        ("message", "change"),
        ("session_message", "peer_message"),
        ("unrecognized_event", "change"),
    ]:
        checked.reset_mock()
        scope.require_events(
            caller, sessions["source"].id, [SessionEventInput(type=event_type, data={})]
        )
        checked.assert_called_once_with(caller, sessions["source"].id, expected)

    checked.reset_mock()
    scope.require_events(
        caller,
        sessions["source"].id,
        [SessionEventInput(type="external_session_status", data={})] * 100,
    )
    checked.assert_called_once_with(caller, sessions["source"].id, "own")


@pytest.mark.parametrize("owned", [True, False])
def test_bound_runner_can_report_after_archival_only_for_its_owner(policy, owned):
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ

    _, sessions, store, connection, _ = policy
    target = sessions["source"]
    target.archived = True
    target.title = "Archived session"
    permissions = Mock()
    permissions.get.return_value = SimpleNamespace(level=LEVEL_OWNER if owned else LEVEL_READ)
    auth = Mock()
    auth.get_user_id.return_value = "owner@example.test"
    scope = AgentSessionScope(store, permission_store=permissions, auth_provider=auth)
    if owned:
        scope.require(connection("mixed"), target.id, "own")
    else:
        with pytest.raises(OmnigentError):
            scope.require(connection("mixed"), target.id, "own")


@pytest.mark.parametrize("source_kind", ["filed", "inherited", "missing", "cycle"])
@pytest.mark.parametrize("legacy", [False, True])
def test_side_chat_ancestry_preserves_project_scope(policy, source_kind, legacy):
    scope, sessions, _, _, session = policy
    source = sessions["source"]
    if source_kind == "inherited":
        source = session("child", parent=source.id)
    side_chat = session("side_chat")
    source_id = {
        "missing": "f" * 32,
        "cycle": side_chat.id,
    }.get(source_kind, source.id)
    if legacy:
        side_chat.labels[SIDE_CHAT_SOURCE_LABEL_KEY] = source_id
    else:
        side_chat.side_chat_parent_id = source_id
    lineage = scope._lineage(scope._get(side_chat.id, {}), {})
    if source_kind in {"missing", "cycle"}:
        assert lineage is None
    else:
        assert lineage is not None
        assert next(row.project_id for row in lineage if row.project_id) == "P"


def test_a_websocket_resolves_its_agent_source_on_every_check(policy):
    """A long-lived connection sees its agent source's current project."""
    scope, sessions, _, connection, _ = policy
    http = connection("named_unfiled")
    websocket = HTTPConnection({**http.scope, "type": "websocket"})
    assert scope.source(websocket) is None
    sessions["unfiled_source"].project_id = "P"
    assert scope.source(websocket) is not None
