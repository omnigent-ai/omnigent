"""Permission observations and owner launch choices stay separate."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.errors import OmnigentError
from omnigent.harnesses.claude_native import bridge, forwarder
from omnigent.runner.native import orchestration as native_runner
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.server.routes._sessions import helpers, orchestration
from omnigent.server.routes._sessions.helpers import SessionLiveness, runner_tunnel_is_up
from omnigent.server.scheduled import harness_settings
from omnigent.server.scheduled.fire import continued_session_problem
from omnigent.server.scheduled.source_session import run_copy_dropped_label_keys
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import (
    _FORK_ONLY_DROPPED_LABEL_KEYS,
    FORK_SOURCE_LABEL_KEY,
)
from omnigent.util.http_retry import RateLimitGate

LAUNCH_MODE_LABEL = "omnigent.claude_native.launch_permission_mode"
PERMISSION_MODE_LABEL = "omnigent.claude_native.permission_mode"
REVISION_LABEL = "omnigent.claude_native.permission_mode_revision"


class _Store:
    def __init__(self, rows: dict[str, object] | None = None) -> None:
        self.args_writes: list[list[str]] = []
        self.label_writes: list[dict[str, str]] = []
        self.rows = dict(rows or {})

    def get_conversation(self, session_id: str) -> object:
        return self.rows.get(session_id)

    def set_labels_if_match(self, session_id, expected, updates) -> bool:
        row = self.rows.get(session_id)
        labels = row.labels if row is not None else {}
        if any(labels.get(key) != value for key, value in expected.items()):
            return False
        labels.update(updates)
        self.label_writes.append(updates)
        return True

    def update_conversation_with_changes(
        self, session_id, *, terminal_launch_args=None, **_kwargs
    ):
        if terminal_launch_args is not None:
            self.args_writes.append(terminal_launch_args)
        return SimpleNamespace(conversation=None)


def _conversation(args: list[str] | None, **labels: str) -> SimpleNamespace:
    return SimpleNamespace(terminal_launch_args=args, labels=dict(labels))


def _event(mode: str, initial: bool = False) -> SessionEventInput:
    return SessionEventInput(
        type="external_permission_mode_change",
        data={"permission_mode": mode, "initial_observation": initial},
    )


def _persist(mode: str, conv: object, store: _Store, *, initial: bool = False):
    published: list[str] = []
    original = helpers._publish_permission_mode
    helpers._publish_permission_mode = lambda _sid, value: published.append(value)
    store.rows.setdefault("session-1", conv)
    try:
        asyncio.run(
            helpers._persist_external_permission_mode_change(
                "session-1", conv, _event(mode, initial), store
            )
        )
    finally:
        helpers._publish_permission_mode = original
    return store.args_writes, store.label_writes, published


@pytest.mark.parametrize(
    ("args", "owner", "expected"),
    [
        # No mode flag: Claude Code's own defaultMode setting applies.
        (None, "auto", None),
        (["--model", "opus"], None, None),
        # No launch memory at all (pre-existing sessions, plain forks): an
        # approval-asking mode is kept, an approval-skipping one is not.
        (["--permission-mode", "auto"], None, "auto"),
        (["--permission-mode", "acceptEdits"], None, "acceptEdits"),
        (["--permission-mode", "bypassPermissions"], None, "default"),
        (["--dangerously-skip-permissions"], None, "default"),
        (["--permission-mode", "dontAsk"], None, "default"),
        # A revoked or different remembered choice relaunches at default.
        (["--permission-mode", "auto"], "", "default"),
        (["--permission-mode", "auto"], "acceptEdits", "default"),
        (["--permission-mode", "auto"], "auto", "auto"),
        (["--permission-mode", "plan"], "auto", "plan"),
        (["--permission-mode", "bypassPermissions"], "bypassPermissions", "bypassPermissions"),
    ],
)
def test_relaunch_requires_owner_choice_for_owner_controlled_modes(args, owner, expected) -> None:
    safe = bridge._safe_stored_permission_args(args, owner)
    assert helpers._claude_native_args_pin_mode(safe) == expected


@pytest.mark.parametrize("args", [None, [], ["--model", "opus"]])
def test_args_without_a_mode_flag_relaunch_unchanged(args) -> None:
    assert bridge._safe_stored_permission_args(args, None) == args
    assert bridge._safe_stored_permission_args(args, "") == args


def test_in_pane_approval_skipping_switch_is_live_only_and_downgrade_persists() -> None:
    conv = _conversation(["--permission-mode", "default"], **{PERMISSION_MODE_LABEL: "default"})
    args, labels, published = _persist("auto", conv, _Store())
    # An approval-skipping switch and a launch-only report move the displayed label
    # only; the relaunch args and owner launch memory never change, and only
    # a safe-mode downgrade persists.
    assert args == [] and labels[0][PERMISSION_MODE_LABEL] == "auto" and published == ["auto"]
    bypass = _conversation(["--permission-mode", "default"], **{PERMISSION_MODE_LABEL: "default"})
    args, labels, _ = _persist("bypassPermissions", bypass, _Store())
    assert (
        args == []
        and LAUNCH_MODE_LABEL not in labels[0]
        and LAUNCH_MODE_LABEL not in bypass.labels
    )
    downgraded = _conversation(
        ["--permission-mode", "auto"], **{LAUNCH_MODE_LABEL: "auto", PERMISSION_MODE_LABEL: "auto"}
    )
    args, labels, _ = _persist("default", downgraded, _Store())
    assert (
        args == [["--permission-mode", "default"]]
        and downgraded.labels[LAUNCH_MODE_LABEL] == "auto"
    )


def test_stale_report_conflicts_and_newer_args_win() -> None:
    stale = _conversation(
        ["--permission-mode", "auto"], **{PERMISSION_MODE_LABEL: "auto", REVISION_LABEL: "old"}
    )
    current = _conversation(
        ["--permission-mode", "plan"], **{PERMISSION_MODE_LABEL: "plan", REVISION_LABEL: "new"}
    )
    with pytest.raises(OmnigentError) as raised:
        _persist("default", stale, _Store({"session-1": current}))
    assert raised.value.code == "conflict"
    # A won compare-and-set still re-reads before the args write.
    conv = _conversation(["--permission-mode", "auto"], **{PERMISSION_MODE_LABEL: "auto"})
    newer = _conversation(["--model", "opus"], **{PERMISSION_MODE_LABEL: "auto"})
    assert _persist("plan", conv, _Store({"session-1": newer}))[0] == []


def test_unknown_preserves_owner_choice_and_stale_unknown_conflicts() -> None:
    conv = _conversation(
        ["--permission-mode", "auto"],
        **{LAUNCH_MODE_LABEL: "auto", PERMISSION_MODE_LABEL: "auto"},
    )
    args, labels, published = _persist("unknown", conv, _Store())
    assert args == [] and conv.labels[LAUNCH_MODE_LABEL] == "auto"
    assert len(labels) == 1 and labels[0][PERMISSION_MODE_LABEL] == "unknown"
    assert published == ["unknown"]

    stale = _conversation(
        ["--permission-mode", "auto"],
        **{LAUNCH_MODE_LABEL: "auto", PERMISSION_MODE_LABEL: "auto", REVISION_LABEL: "old"},
    )
    current = _conversation(
        ["--permission-mode", "acceptEdits"],
        **{PERMISSION_MODE_LABEL: "acceptEdits", REVISION_LABEL: "new"},
    )
    with pytest.raises(OmnigentError):
        _persist("unknown", stale, _Store({"session-1": current}))
    assert current.labels[PERMISSION_MODE_LABEL] == "acceptEdits"


def test_role_session_records_unknown_but_still_refuses_approval_skipping() -> None:
    role_labels = {"omnigent.role_approval_required": "1", PERMISSION_MODE_LABEL: "default"}
    conv = _conversation(["--permission-mode", "default"], **role_labels)
    args, labels, published = _persist("unknown", conv, _Store())
    assert (
        args == [] and labels[0][PERMISSION_MODE_LABEL] == "unknown" and published == ["unknown"]
    )
    with pytest.raises(OmnigentError):
        _persist(
            "bypassPermissions",
            _conversation(["--permission-mode", "default"], **role_labels),
            _Store(),
        )


def _review_exempt(session: object) -> bool:
    """Whether a scheduled task's review is waived for *session* (any mode but ``ask``)."""
    return harness_settings.scheduled_task_review(session, "claude-native") != "ask"


def _continuation_task(permission_mode: str | None = "default") -> SimpleNamespace:
    return SimpleNamespace(
        agent_id="a",
        permission_mode=permission_mode,
        base_branch=None,
        host_id=None,
        execution_target="connected_host",
        workspace=None,
    )


def _continuable(
    args: list[str] | None,
    runner_id: str | None,
    *,
    runner_last_seen: int | None = None,
    **labels: str,
) -> SimpleNamespace:
    conv = _conversation(args, **labels)
    conv.id, conv.agent_id, conv.archived, conv.parent_conversation_id = "s", "a", False, None
    conv.runner_id = runner_id
    conv.runner_last_seen = runner_last_seen
    return conv


def _liveness(conv: SimpleNamespace, tunnels: dict[str, object] | None = None):
    """The server's runner liveness for *conv*, from its row and this replica's tunnels."""

    def lookup(ids: list[str]) -> dict[str, SessionLiveness]:
        up = runner_tunnel_is_up(conv.runner_id, conv.runner_last_seen, tunnels or {})
        return {sid: SessionLiveness(runner_online=up, host_online=True) for sid in ids}

    return lookup


def _problem(
    task: SimpleNamespace, conv: SimpleNamespace, tunnels: dict[str, object] | None = None
):
    return asyncio.run(
        continued_session_problem(
            task,
            conv,
            host_store=None,
            permission_store=None,
            liveness_lookup=_liveness(conv, tunnels),
        )
    )


def test_unknown_blocks_approval_automations_but_allows_inherit() -> None:
    conv = _continuable(
        ["--permission-mode", "bypassPermissions"],
        "runner-1",
        runner_last_seen=int(time.time()),
        **{PERMISSION_MODE_LABEL: "unknown"},
    )
    task = _continuation_task()
    problem = _problem(task, conv)
    assert problem is not None and problem[1] == "permission_mode_not_allowed"
    task.permission_mode = None
    assert _problem(task, conv) is None


@pytest.mark.parametrize("mode", ["default", "plan", "acceptEdits", "auto"])
@pytest.mark.parametrize("runner_last_seen", [None, 0])
def test_stopped_unknown_session_still_bound_to_its_runner_continues(
    mode, runner_last_seen
) -> None:
    # Stop, idle shutdown, a crash or a host restart clears or ages the stamp but keeps runner_id.
    conv = _continuable(
        ["--permission-mode", "auto"],
        "runner-1",
        runner_last_seen=runner_last_seen,
        **{PERMISSION_MODE_LABEL: "unknown"},
    )
    assert _problem(_continuation_task(mode), conv) is None


@pytest.mark.parametrize("mode", ["default", "plan", "acceptEdits", "auto"])
@pytest.mark.parametrize("live", ["fresh_stamp", "registered_tunnel"])
def test_live_unknown_session_is_refused(mode, live) -> None:
    conv = _continuable(
        ["--permission-mode", "auto"],
        "runner-1",
        runner_last_seen=int(time.time()) if live == "fresh_stamp" else None,
        **{PERMISSION_MODE_LABEL: "unknown"},
    )
    tunnels = {"runner-1": object()} if live == "registered_tunnel" else None
    problem = _problem(_continuation_task(mode), conv, tunnels)
    assert problem is not None and problem[1] == "permission_mode_not_allowed"


def test_stopped_unknown_session_bound_to_its_runner_keeps_the_relaunch_mode_check() -> None:
    conv = _continuable(
        ["--permission-mode", "bypassPermissions"],
        "runner-1",
        **{PERMISSION_MODE_LABEL: "unknown", LAUNCH_MODE_LABEL: "bypassPermissions"},
    )
    problem = _problem(_continuation_task(), conv)
    assert problem is not None and "bypassPermissions" in problem[0]


def test_unknown_session_bound_to_a_runner_is_refused_without_a_liveness_lookup() -> None:
    conv = _continuable(
        ["--permission-mode", "auto"], "runner-1", **{PERMISSION_MODE_LABEL: "unknown"}
    )
    problem = asyncio.run(
        continued_session_problem(
            _continuation_task(), conv, host_store=None, permission_store=None
        )
    )
    assert problem is not None and problem[1] == "permission_mode_not_allowed"


@pytest.mark.parametrize(
    ("args", "memory"),
    [
        (["--permission-mode", "default"], None),
        (["--permission-mode", "plan"], None),
        (["--permission-mode", "acceptEdits"], None),
        (["--permission-mode", "auto"], None),
        (["--permission-mode", "auto"], "auto"),
        (["--permission-mode", "bypassPermissions"], ""),
        (["--permission-mode", "bypassPermissions"], "auto"),
    ],
)
def test_stopped_unknown_session_continues_in_its_relaunch_mode(args, memory) -> None:
    labels = {PERMISSION_MODE_LABEL: "unknown"}
    if memory is not None:
        labels[LAUNCH_MODE_LABEL] = memory
    conv = _continuable(args, None, **labels)
    assert (
        asyncio.run(
            continued_session_problem(
                _continuation_task(), conv, host_store=None, permission_store=None
            )
        )
        is None
    )


def test_stopped_unknown_session_without_owner_memory_relaunches_at_default() -> None:
    # Bypass args with no owner memory relaunch at default, so the stopped session may continue.
    conv = _continuable(
        ["--permission-mode", "bypassPermissions"], None, **{PERMISSION_MODE_LABEL: "unknown"}
    )
    assert (
        asyncio.run(
            continued_session_problem(
                _continuation_task(), conv, host_store=None, permission_store=None
            )
        )
        is None
    )


def test_stopped_unknown_session_with_owner_memory_for_bypass_is_refused() -> None:
    conv = _continuable(
        ["--permission-mode", "bypassPermissions"],
        None,
        **{PERMISSION_MODE_LABEL: "unknown", LAUNCH_MODE_LABEL: "bypassPermissions"},
    )
    problem = asyncio.run(
        continued_session_problem(
            _continuation_task(), conv, host_store=None, permission_store=None
        )
    )
    assert problem is not None and problem[1] == "permission_mode_not_allowed"


def test_trusted_launch_sources_and_continuations_keep_only_matching_choices() -> None:
    args, labels = harness_settings.permission_mode_launch_options("claude-native", "auto")
    assert args == ["--permission-mode", "auto"] and labels == {}
    assert (
        helpers._labels_with_remembered_launch_mode(
            {}, ["--permission-mode", "auto"], explicitly_selected=False
        )
        is None
    )
    assert helpers._labels_with_remembered_launch_mode(
        {}, ["--permission-mode", "auto"], explicitly_selected=True
    ) == {LAUNCH_MODE_LABEL: "auto"}
    assert (
        helpers._remembered_claude_continuation_mode(
            {LAUNCH_MODE_LABEL: "auto"}, ["--permission-mode", "auto"]
        )
        == "auto"
    )
    assert (
        helpers._remembered_claude_continuation_mode(
            {LAUNCH_MODE_LABEL: "auto"}, ["--permission-mode", "plan"]
        )
        is None
    )
    assert LAUNCH_MODE_LABEL in run_copy_dropped_label_keys(
        {LAUNCH_MODE_LABEL: "auto"}, agent_changed=False
    )
    assert LAUNCH_MODE_LABEL in _FORK_ONLY_DROPPED_LABEL_KEYS


def test_mode_labels_are_server_owned() -> None:
    for key in (LAUNCH_MODE_LABEL, PERMISSION_MODE_LABEL, REVISION_LABEL):
        for value in ("auto", ""):
            with pytest.raises(OmnigentError):
                helpers._reject_server_reserved_label_seed({key: value})


def test_create_drops_copied_permission_state_labels() -> None:
    """Native /clear copies its predecessor's labels; the create drops what grants anything."""
    labels = {
        LAUNCH_MODE_LABEL: "bypassPermissions",
        REVISION_LABEL: "abc",
        PERMISSION_MODE_LABEL: "auto",
        PERMISSION_MODE_LABEL.upper(): "plan",
        "user.label": "kept",
    }
    helpers._reject_server_reserved_label_seed(labels, at_creation=True)
    assert labels == {PERMISSION_MODE_LABEL: "auto", "user.label": "kept"}


def test_snapshot_loaders_keep_owner_memory_when_live_mode_is_unknown() -> None:
    snapshot = RunnerSessionInitSnapshot(
        created_at=1,
        updated_at=1,
        terminal_launch_args=["--permission-mode", "auto"],
        labels={LAUNCH_MODE_LABEL: "auto", PERMISSION_MODE_LABEL: "unknown"},
    )
    envelope = RunnerSessionInitEnvelope(
        protocol_version=2, server_version="test", session_id="s", agent_id="a", snapshot=snapshot
    )
    metadata = native_runner._claude_launch_metadata_from_envelope(envelope)
    assert (
        helpers._claude_native_args_pin_mode(
            bridge._safe_stored_permission_args(
                metadata.terminal_launch_args, metadata.owner_permission_mode
            )
        )
        == "auto"
    )
    response = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "terminal_launch_args": ["--permission-mode", "auto"],
            "labels": {LAUNCH_MODE_LABEL: "auto", PERMISSION_MODE_LABEL: "unknown"},
        },
    )
    client = SimpleNamespace(get=AsyncMock(return_value=response))
    legacy = asyncio.run(native_runner._load_legacy_claude_launch_metadata(client, "s"))
    assert (
        helpers._claude_native_args_pin_mode(
            bridge._safe_stored_permission_args(
                legacy.terminal_launch_args, legacy.owner_permission_mode
            )
        )
        == "auto"
    )


def test_unreadable_footer_is_debounced(monkeypatch: pytest.MonkeyPatch) -> None:
    send = AsyncMock()
    monkeypatch.setattr(forwarder, "_post_external_permission_mode_change", send)
    state = forwarder._ForwardDedupeState(permission_mode_change_pending=True)
    for _ in range(2):
        asyncio.run(
            forwarder._relay_permission_mode(None, session_id="s", mode=None, dedupe=state)
        )
    send.assert_not_awaited()
    asyncio.run(forwarder._relay_permission_mode(None, session_id="s", mode=None, dedupe=state))
    asyncio.run(forwarder._relay_permission_mode(None, session_id="s", mode=None, dedupe=state))
    assert send.await_count == 1 and send.await_args.kwargs["mode"] == "unknown"


def test_mode_report_waits_for_the_shared_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    request = httpx.Request("POST", "http://test/v1/sessions/s/events")
    limited = httpx.Response(429, headers={"Retry-After": "6"}, request=request)
    send = AsyncMock(
        side_effect=[httpx.HTTPStatusError("limited", request=request, response=limited), None]
    )
    monkeypatch.setattr(forwarder, "_post_external_permission_mode_change", send)
    gate = RateLimitGate()
    state = forwarder._ForwardDedupeState()

    def relay() -> None:
        asyncio.run(
            forwarder._relay_permission_mode(
                None, session_id="s", mode="auto", dedupe=state, rate_limit_gate=gate
            )
        )

    relay()
    assert send.await_count == 1 and gate.remaining_s() >= 5
    # A later poll inside the Retry-After window does not post again.
    relay()
    assert send.await_count == 1
    monkeypatch.setattr(gate, "remaining_s", lambda: 0.0)
    relay()
    assert send.await_count == 2 and state.posted_permission_mode == "auto"


def test_open_decision_dialog_does_not_count_toward_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    send = AsyncMock()
    monkeypatch.setattr(forwarder, "_post_external_permission_mode_change", send)
    state = forwarder._ForwardDedupeState(
        posted_permission_mode="auto", observed_permission_mode="auto"
    )
    for _ in range(5):
        asyncio.run(
            forwarder._relay_permission_mode(
                None, session_id="s", mode=None, dedupe=state, decision_dialog=True
            )
        )
    send.assert_not_awaited()
    assert state.posted_permission_mode == "auto"


def test_unreadable_pane_reads_as_unknown_even_with_saved_owner_controlled_args() -> None:
    """A debounced unknown report reads as ``None``, not the saved mode."""
    unknown = _conversation(["--permission-mode", "auto"], **{PERMISSION_MODE_LABEL: "unknown"})
    assert harness_settings.session_permission_mode(unknown, "claude-native") is None
    # A readable report still reports the mode it names.
    readable = _conversation(["--permission-mode", "auto"], **{PERMISSION_MODE_LABEL: "auto"})
    assert harness_settings.session_permission_mode(readable, "claude-native") == "auto"


def test_saved_approval_skipping_mode_without_owner_memory_does_not_exempt_review() -> None:
    """Saved approval-skipping args without owner memory never skip scheduled-task review."""
    args = ["--permission-mode", "bypassPermissions"]
    bare = SimpleNamespace(terminal_launch_args=args, labels={}, parent_conversation_id=None)
    assert not _review_exempt(bare)
    remembered = SimpleNamespace(
        terminal_launch_args=args,
        labels={LAUNCH_MODE_LABEL: "bypassPermissions"},
        parent_conversation_id=None,
    )
    assert _review_exempt(remembered)


@pytest.mark.parametrize(
    ("args", "memory", "launch_args", "exempt"),
    [
        # Absent memory keeps an approval-asking auto, and its review exemption.
        (["--permission-mode", "auto"], None, ["--permission-mode", "auto"], True),
        (["--permission-mode", "auto"], "auto", ["--permission-mode", "auto"], True),
        # Revoked (explicit empty) or mismatched memory relaunches at default, so review applies.
        (["--permission-mode", "auto"], "", ["--permission-mode", "default"], False),
        (["--permission-mode", "auto"], "acceptEdits", ["--permission-mode", "default"], False),
        (
            ["--permission-mode", "bypassPermissions"],
            None,
            ["--permission-mode", "default"],
            False,
        ),
        (
            ["--permission-mode", "bypassPermissions"],
            "bypassPermissions",
            ["--permission-mode", "bypassPermissions"],
            True,
        ),
        (["--permission-mode", "bypassPermissions"], "", ["--permission-mode", "default"], False),
        (
            ["--permission-mode", "bypassPermissions"],
            "auto",
            ["--permission-mode", "default"],
            False,
        ),
    ],
)
def test_saved_auto_review_exemption_follows_the_relaunch_mode(
    args: list[str], memory: str | None, launch_args: list[str], exempt: bool
) -> None:
    """The review exemption reads the mode the runner relaunches in."""
    labels = {} if memory is None else {LAUNCH_MODE_LABEL: memory}
    assert bridge._safe_stored_permission_args(args, memory) == launch_args
    assert bridge.claude_effective_permission_mode(args, memory) == (
        bridge.claude_launch_permission_mode(launch_args)
    )
    session = SimpleNamespace(
        terminal_launch_args=args, labels=labels, parent_conversation_id=None
    )
    assert _review_exempt(session) is exempt


def test_unknown_creator_passes_default_not_its_saved_owner_controlled_args() -> None:
    """A worker of an unreadable creator inherits the approval-asking default."""
    creator = _conversation(["--permission-mode", "auto"], **{PERMISSION_MODE_LABEL: "unknown"})
    assert harness_settings.creator_session_launch_options(
        creator, harness="claude-native", creator_harness="claude-native", on_creator_host=True
    ) == (["--permission-mode", "default"], {})


@pytest.mark.parametrize(
    ("spec_mode", "launch_args", "expected"),
    [
        # A mode-less spec gives None on both sides; inherited args never pin the spec.
        (None, None, False),
        (None, ["--permission-mode", "auto"], False),
        # The spec must declare the owner-controlled mode the final args carry.
        ("auto", ["--permission-mode", "auto"], True),
        ("auto", ["--permission-mode", "acceptEdits"], False),
        ("plan", ["--permission-mode", "plan"], False),
    ],
)
def test_spec_pins_only_the_owner_controlled_mode_it_declares(
    spec_mode, launch_args, expected
) -> None:
    config = {} if spec_mode is None else {"permission_mode": spec_mode}
    spec = SimpleNamespace(executor=SimpleNamespace(config=config))
    assert orchestration._spec_pins_launch_mode(spec, launch_args) is expected


@pytest.mark.parametrize(
    "args",
    [
        None,
        [],
        ["--permission-mode=auto"],
        ["--permission-mode", "plan", "--permission-mode", "auto"],
        ["--dangerously-skip-permissions", "--permission-mode", "default"],
        ["--", "--permission-mode", "auto"],
        ["--permission-mode", "not-a-mode"],
    ],
)
def test_pin_mode_parser_is_the_launchers_parser(args) -> None:
    assert helpers._claude_native_args_pin_mode(args) == bridge.claude_launch_permission_mode(args)


class _ForkStore:
    def __init__(self, source: object) -> None:
        self.source = source
        self.writes: list[tuple[list[str], dict[str, str]]] = []

    def get_conversation(self, session_id: str) -> object | None:
        return self.source if session_id == self.source.id else None

    def update_conversation_with_changes(
        self, session_id, *, terminal_launch_args=None, label_updates=None, **_kwargs
    ):
        self.writes.append((terminal_launch_args, dict(label_updates or {})))
        return


@pytest.mark.parametrize(
    ("observed", "remembered", "keeps_memory"),
    [("auto", "auto", True), ("default", "auto", False)],
)
def test_cross_host_fork_keeps_memory_only_when_its_args_still_pin_it(
    observed: str, remembered: str, keeps_memory: bool
) -> None:
    # A fork moved to another host keeps the owner's choice only when the rebuilt args pin it.
    args = ["--permission-mode", remembered, "--mcp-config", "/src/mcp.json"]
    source = SimpleNamespace(
        id="src",
        host_id="host-a",
        parent_conversation_id=None,
        runner_id=None,
        labels={},
        terminal_launch_args=args,
    )
    store = _ForkStore(source)
    fork = SimpleNamespace(
        id="fork",
        host_id="host-b",
        parent_conversation_id=None,
        runner_id=None,
        terminal_launch_args=args,
        labels={
            FORK_SOURCE_LABEL_KEY: "src",
            helpers._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: helpers._CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
            helpers._CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: observed,
            helpers._CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: remembered,
        },
    )

    helpers._drop_claude_launch_args_from_another_host(store, fork)

    ((written_args, label_updates),) = store.writes
    assert written_args == ["--permission-mode", observed]
    expected_updates = (
        {} if keeps_memory else {helpers._CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: ""}
    )
    assert label_updates == expected_updates


@pytest.mark.parametrize(
    ("stored_mode", "labels", "written_args", "label_updates"),
    [
        # A pre-deploy or another user's fork has no launch memory: the stored auto is kept
        # under the legacy allowance and no revocation is written.
        ("auto", {}, ["--permission-mode", "auto"], {}),
        ("auto", {PERMISSION_MODE_LABEL: "auto"}, ["--permission-mode", "auto"], {}),
        (
            "acceptEdits",
            {PERMISSION_MODE_LABEL: "acceptEdits"},
            ["--permission-mode", "acceptEdits"],
            {},
        ),
        # A pane label is never the source of an approval-skipping mode.
        ("auto", {PERMISSION_MODE_LABEL: "acceptEdits"}, ["--permission-mode", "auto"], {}),
        (None, {PERMISSION_MODE_LABEL: "auto"}, [], {}),
        # A downgrade observed in the pane is kept without writing memory.
        ("auto", {PERMISSION_MODE_LABEL: "default"}, ["--permission-mode", "default"], {}),
        # An unreadable live mode keeps the owner's choice when it matches the stored args.
        (
            "auto",
            {PERMISSION_MODE_LABEL: "unknown", LAUNCH_MODE_LABEL: "auto"},
            ["--permission-mode", "auto"],
            {},
        ),
        # A revoked memory stays revoked, and the stored approval-skipping mode is not restored.
        ("auto", {LAUNCH_MODE_LABEL: ""}, [], {LAUNCH_MODE_LABEL: ""}),
    ],
)
def test_cross_host_fork_grants_only_what_stored_args_or_matching_memory_authorize(
    stored_mode: str | None,
    labels: dict[str, str],
    written_args: list[str],
    label_updates: dict[str, str],
) -> None:
    permission = ["--permission-mode", stored_mode] if stored_mode else []
    args = [*permission, "--mcp-config", "/src/mcp.json"]
    source = SimpleNamespace(
        id="src",
        host_id="host-a",
        parent_conversation_id=None,
        runner_id=None,
        labels={},
        terminal_launch_args=args,
    )
    store = _ForkStore(source)
    fork = SimpleNamespace(
        id="fork",
        host_id="host-b",
        parent_conversation_id=None,
        runner_id=None,
        terminal_launch_args=args,
        labels={
            FORK_SOURCE_LABEL_KEY: "src",
            helpers._CLAUDE_NATIVE_WRAPPER_LABEL_KEY: helpers._CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
            **labels,
        },
    )

    helpers._drop_claude_launch_args_from_another_host(store, fork)

    ((got_args, got_updates),) = store.writes
    assert got_args == written_args
    assert got_updates == label_updates
