"""
Unit tests for :mod:`omnigent.runtime.pending_inputs`.

The pending-inputs index holds web-composer user messages on
native-terminal sessions that haven't yet round-tripped back through
the transcript forwarder. It backs the optimistic "queued message"
bubble across a client re-bind by replaying un-consumed messages into
the session snapshot. Tests here pin its core invariants directly:

* :func:`record` assigns a unique id and :func:`snapshot_for` replays
  entries in FIFO (insertion) order with their content verbatim.
* :func:`resolve_oldest` drains the oldest entry (FIFO) and returns its
  id, regardless of the persisted message's text — the transcript
  reformats text (reply quotes, attachment markers), so order is the
  only reliable correlation signal. Returns ``None`` when empty.
* :func:`resolve` removes an entry by id (the forward-failed rollback
  path) and is idempotent.
* Stale entries are evicted after :data:`pending_inputs._TTL_S` — the
  ghost-cleanup backstop for a message the TUI never accepted.

The wire-up between the route layer and the index (record on POST,
drain at persist, replay in the snapshot) is covered by the server
route tests; this file tests the module in isolation.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.runtime import pending_inputs
from omnigent.runtime.project_instructions_notice import normalize_person_text


def test_unknown_delivery_stage_is_observable_without_overwriting_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=pending_inputs.__name__)
    pending_id = pending_inputs.record("conv", [_text_block("hello")])
    pending_inputs.mark_delivery_stage("conv", pending_id, "typo")  # type: ignore[arg-type]
    assert (
        pending_inputs.delivery_attributes_for("conv", pending_id)["last_delivery_stage"]
        == "server_queued"
    )
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "native_input_invalid_delivery_stage"
    ]
    assert record.attributes["pending_id"] == pending_id


@pytest.mark.parametrize("hold", [True, False])
@pytest.mark.parametrize("interrupted", [True, False])
def test_delivery_identity_and_original_enqueue_time_survive_retry_and_restore(
    hold: bool, interrupted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(
        pending_inputs, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    )
    first = pending_inputs.record("conv", [_text_block("private first")], stable_id="a" * 32)
    original = pending_inputs.delivery_attributes_for("conv", first)
    original_context = pending_inputs.delivery_attributes_for(
        "conv", first, with_submit_context=True
    )
    token = pending_inputs.notice_token_for("conv", first)
    now = 101.0
    assert (
        pending_inputs.record("conv", [_text_block("private first")], stable_id="a" * 32) == first
    )
    pending_inputs.mark_delivery_stage("conv", first, "forward_accepted")
    if interrupted:
        pending_inputs.mark_interrupted("conv", [first])
    pending_inputs.record("conv", [_text_block("second")], stable_id="b" * 32)
    match = pending_inputs.resolve_matching_text("conv", " second  ", hold=hold)
    assert match.match_method == "normalized_text"
    [skipped] = match.uncertain if interrupted else match.skipped
    assert skipped.pending_id == first
    assert skipped.interrupted is interrupted
    now = 105.0
    pending_inputs.restore("conv", skipped)
    restored = pending_inputs.delivery_attributes_for("conv", first)
    assert restored == {
        **original,
        "pending_age_ms": 5000,
        "last_delivery_stage": "forward_accepted",
    }
    assert restored["input_enqueued_at_ms"] == 100000
    restored_context = pending_inputs.delivery_attributes_for(
        "conv", first, with_submit_context=True
    )
    for key in ("queued_behind", "state_at_submit"):
        assert restored_context[key] == original_context[key]
    assert "private first" not in repr(restored)
    assert token and pending_inputs.notice_token_for("conv", first) == token
    redrained = pending_inputs.resolve("conv", first)
    assert redrained is not None and redrained.interrupted is interrupted


def test_completed_lifecycle_classifies_a_later_skip_by_stable_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(
        pending_inputs, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    )
    first = pending_inputs.record("conv", [_text_block("first")], stable_id="a" * 32)
    pending_inputs.mark_lifecycle(
        "conv",
        "a" * 32,
        stage="native_turn_completed",
        reason_code="response_completed",
        lifecycle_response_id="resp_first",
    )
    pending_inputs.mark_delivery_stage("conv", first, "forward_accepted")
    now = 105.0
    pending_inputs.record("conv", [_text_block("second")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text("conv", "second")
    [skipped] = match.skipped
    classified = pending_inputs.classify_missing_native_record(skipped)

    assert classified.pending_id == first
    assert pending_inputs.delivery_attributes(classified) == {
        "input_stable_id": "a" * 32,
        "pending_id": first,
        "delivery_attempt_id": skipped.delivery_attempt_id,
        "input_enqueued_at_ms": skipped.input_enqueued_at_ms,
        "last_delivery_stage": "native_turn_completed",
        "pending_age_ms": 5000,
        "cause_class": "accepted_missing_native_record",
        "reason_code": "completed_without_native_record",
        "lifecycle_response_id": "resp_first",
    }


def test_cancelled_lifecycle_is_drained_as_interrupted_not_missing() -> None:
    first = pending_inputs.record("conv", [_text_block("first")], stable_id="a" * 32)
    assert (
        pending_inputs.mark_lifecycle(
            "conv",
            "a" * 32,
            stage="native_turn_cancelled",
            cause_class="interrupted_or_lifecycle",
            reason_code="response_cancelled",
        )
        == first
    )
    pending_inputs.mark_interrupted("conv", [first])
    pending_inputs.record("conv", [_text_block("second")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text("conv", "second")

    assert match.skipped == []
    [interrupted] = match.uncertain
    assert interrupted.pending_id == first
    assert interrupted.cause_class == "interrupted_or_lifecycle"
    assert interrupted.reason_code == "response_cancelled"


@pytest.mark.parametrize("mismatch", [None, "session", "pending", "attempt", "stable", "missing"])
def test_lifecycle_without_client_id_requires_its_exact_delivery_attempt(
    mismatch: str | None,
) -> None:
    first = pending_inputs.record("conv", [_text_block("first")])
    second = pending_inputs.record("conv", [_text_block("second")])
    identity = pending_inputs.delivery_attributes_for("conv", first)
    attempt = str(identity["delivery_attempt_id"])

    matched = pending_inputs.mark_lifecycle(
        "other" if mismatch == "session" else "conv",
        "a" * 32 if mismatch == "stable" else None,
        pending_id=second if mismatch == "pending" else first,
        delivery_attempt_id=(
            "b" * 32 if mismatch == "attempt" else None if mismatch == "missing" else attempt
        ),
        stage="native_turn_completed",
    )

    assert matched == (first if mismatch is None else None)
    assert pending_inputs.delivery_attributes_for("conv", first)["last_delivery_stage"] == (
        "native_turn_completed" if mismatch is None else "server_queued"
    )
    assert (
        pending_inputs.delivery_attributes_for("conv", second)["last_delivery_stage"]
        == "server_queued"
    )


@pytest.fixture(autouse=True)
def _clean_pending_inputs_index() -> Iterator[None]:
    """
    Reset the module-global pending-inputs dict between tests.

    The index is process-global; without this fixture a leaked entry
    would change the snapshot/match behavior of every later test.
    """
    pending_inputs.reset_for_tests()
    yield
    pending_inputs.reset_for_tests()


def _text_block(text: str) -> dict[str, object]:
    """
    Build a minimal ``input_text`` content block.

    :param text: The message text, e.g. ``"hello"``.
    :returns: A content block dict, e.g.
        ``{"type": "input_text", "text": "hello"}``.
    """
    return {"type": "input_text", "text": text}


def test_record_then_snapshot_preserves_order_and_content() -> None:
    """
    Snapshot replays recorded messages FIFO with content verbatim.

    Proves a (re)connecting client re-hydrates exactly what it posted,
    in submission order. A failure here means the snapshot lost an
    entry, reordered them, or mangled the content blocks — the bubble
    would render wrong or vanish on re-bind.
    """
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    snap = pending_inputs.snapshot_for("conv_a")
    # Two distinct ids in insertion order — not deduped, not reordered.
    assert [e["pending_id"] for e in snap] == [first, second]
    assert first != second
    # Content round-trips verbatim (real file ids / text survive replay).
    assert snap[0]["content"] == [_text_block("first")]
    assert snap[1]["content"] == [_text_block("second")]


@pytest.mark.parametrize("content_source", ["enqueue", "snapshot", "held_drain"])
def test_snapshot_returns_deep_copies(content_source: str) -> None:
    """
    Mutating caller-owned or returned content must not corrupt the queue.

    The snapshot is serialized onto the wire; a shallow copy would let
    a caller's mutation leak back into the index and poison a later
    replay. Asserts the stored content is unchanged after mutation.
    """
    content = [_text_block("orig"), {"type": "input_image", "file_id": "file_original"}]
    pending_id = pending_inputs.record("conv_a", content)
    if content_source == "snapshot":
        content = pending_inputs.snapshot_for("conv_a")[0]["content"]
    elif content_source == "held_drain":
        pending = pending_inputs.resolve_oldest("conv_a", hold=True)
        assert pending is not None
        content = pending.content
    content[0]["text"] = "mutated"
    content[1]["file_id"] = "file_replaced"
    content.append(_text_block("added later"))

    # Re-read: the index still holds the original text, not "mutated".
    expected = [_text_block("orig"), {"type": "input_image", "file_id": "file_original"}]
    assert pending_inputs.snapshot_for("conv_a")[0]["content"] == expected
    drained = pending_inputs.resolve("conv_a", pending_id)
    assert drained is not None and drained.content == expected


def test_resolve_oldest_drains_fifo_and_returns_entry() -> None:
    """
    A persisted message drains the oldest pending entry (FIFO).

    This is the dedupe that stops the now-committed item from
    double-rendering next to its stale optimistic bubble. Per-session
    SSE ordering means the i-th persisted user message is the i-th
    queued one, so draining is oldest-first. Asserts the first recorded
    entry drains first (with its id + content) and the second remains.
    """
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    drained = pending_inputs.resolve_oldest("conv_a")
    # Oldest entry drains first; its id is echoed back so the client can
    # drop that bubble by id, and its content lets the caller fold file
    # blocks into the durable item.
    assert drained is not None
    assert drained.pending_id == first
    assert drained.content == [_text_block("first")]
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [second]
    # Then the next-oldest.
    assert pending_inputs.resolve_oldest("conv_a").pending_id == second  # type: ignore[union-attr]
    assert pending_inputs.snapshot_for("conv_a") == []


def test_resolve_oldest_returns_none_when_empty() -> None:
    """
    Draining with nothing pending returns ``None``.

    A message typed directly in the TUI on a session with no queued web
    messages has no pending entry; the caller then renders it as a plain
    committed item (``cleared_pending_id`` is ``None``).
    """
    assert pending_inputs.resolve_oldest("conv_a") is None


def test_resolve_oldest_drains_regardless_of_reformatted_text() -> None:
    """
    Regression: a queued message drains even when the transcript
    reformats its text (reply-quote / attachment markers / whitespace).

    The bug: matching the pending entry to the persisted item *by text*
    broke when the native transcript reformatted the message — e.g. a
    reply-quote POSTed as ``"> quoted\\n\\nmy question"`` round-tripped
    back as differently-formatted text. The text match then failed, the
    entry never drained, and the message double-rendered (committed
    bubble + stranded pending bubble) and survived reload until the TTL.

    FIFO draining is immune: it ignores the content entirely. Here the
    stored content (with blockquote markers) is drained by order even
    though the persisted text it corresponds to looks nothing like it.
    """
    quoted = [_text_block("> modeling a crash where set_offline never ran)\n\nIs this the only?")]
    pid = pending_inputs.record("conv_a", quoted)

    # The persisted/round-tripped text is irrelevant to draining — order
    # is the only signal. The entry drains and is gone (no ghost).
    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None and drained.pending_id == pid
    assert pending_inputs.snapshot_for("conv_a") == []


def test_resolve_oldest_returns_content_with_file_blocks() -> None:
    """
    The drained entry carries its file blocks for durable merge.

    Native transcript items are text-only, so the persist site folds the
    drained entry's image/file blocks into the durable item to keep the
    image in history. That only works if :func:`resolve_oldest` hands
    back the original content (with real ``file_id``s), not just the id.
    """
    content = [
        {"type": "input_image", "file_id": "file_real", "filename": "a.png"},
        _text_block("look"),
    ]
    pending_inputs.record("conv_a", content)

    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None
    # The image block survives the drain so the caller can re-attach it.
    assert drained.content == content


def test_resolve_matching_text_skips_older_unmatched_entries() -> None:
    """Kiro can match the accepted prompt and identify older failed inputs."""
    first = pending_inputs.record(
        "conv_a", [_text_block("!!!! XOXOX !!!!")], created_by="alice@example.com"
    )
    second = pending_inputs.record("conv_a", [_text_block("tell me a joke")])

    drained = pending_inputs.resolve_matching_text("conv_a", "tell me a joke")

    assert drained.matched is not None
    assert drained.matched.pending_id == second
    assert drained.matched.content == [_text_block("tell me a joke")]
    assert [entry.pending_id for entry in drained.skipped] == [first]
    assert drained.skipped[0].content == [_text_block("!!!! XOXOX !!!!")]
    assert drained.skipped[0].created_by == "alice@example.com"
    assert pending_inputs.snapshot_for("conv_a") == []


def test_resolve_matching_text_normalizes_each_queued_entry_once() -> None:
    """Echoes normalize only their own text; a queued entry's form is computed once."""
    normalized: list[str] = []

    def normalizer(text: str) -> str:
        normalized.append(text)
        return text.lower()

    ids = [
        pending_inputs.record("conv_a", [_text_block(text)]) for text in ("One", "Two", "Three")
    ]
    matches = [
        pending_inputs.resolve_matching_text(
            "conv_a", text, hold=True, report_ambiguity=True, text_normalizer=normalizer
        ).matched
        for text in ("ONE", "two", "three", "four")
    ]

    assert sorted(normalized) == sorted(["One", "Two", "Three", "ONE", "two", "three", "four"])
    assert [match.pending_id if match else None for match in matches] == [*ids, None]
    # Each match is held for its persist, so none is left for a later echo.
    assert pending_inputs.pending_ids("conv_a") == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == ids


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("older_neutralized", [False, True, None])
@pytest.mark.parametrize("newer_neutralized", [False, True, None])
@pytest.mark.parametrize(
    ("older_text", "newer_text", "attachments"),
    [
        ("Hello", "hello", False),
        ("‹omnigent-project-instructions>Hi", "<omnigent-project-instructions>Hi", True),
        ("<omnigent-project-instructions>Hi", "‹omnigent-project-instructions>Hi", True),
    ],
)
def test_echo_matches_each_inputs_dispatch_form(
    prepared: bool,
    older_neutralized: bool | None,
    newer_neutralized: bool | None,
    older_text: str,
    newer_text: str,
    attachments: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normalizer = normalize_person_text if attachments else str.lower
    contents = [[_text_block(text)] for text in (older_text, newer_text)]
    if attachments:
        for index, content in enumerate(contents):
            content.append({"type": "input_image", "url": f"https://example.com/{index}.png"})
    older = pending_inputs.record(
        "conv", contents[0], text_neutralized=older_neutralized, created_by="older@example.com"
    )
    newer = pending_inputs.record(
        "conv", contents[1], text_neutralized=newer_neutralized, created_by="newer@example.com"
    )
    echo = f"[Attached: /tmp/target.png]\n\n{newer_text}" if attachments else newer_text
    forms = (
        pending_inputs.prepare_echo(pending_inputs.echo_snapshot("conv", normalizer), echo)
        if prepared
        else None
    )
    if prepared:
        for name in ("_strip_generated_markers", "_collapse_whitespace"):
            monkeypatch.setattr(pending_inputs, name, Mock(side_effect=AssertionError(name)))

    match = pending_inputs.resolve_matching_text(
        "conv",
        echo,
        hold=True,
        text_normalizer=normalizer,
        report_ambiguity=True,
        echo_forms=forms,
    )
    monkeypatch.undo()

    assert match.matched is not None
    index = int(older_neutralized is False)
    assert match.matched.pending_id == (newer if index else older)
    assert match.matched.content == contents[index]
    assert match.matched.created_by == ("newer@example.com" if index else "older@example.com")
    method = "attachment_normalized_text" if attachments else "normalized_text"
    assert match.match_method == (method if index else f"ambiguous_{method}")
    pending_inputs.release("conv", match.matched)
    for skipped in [*match.skipped, *match.uncertain]:
        pending_inputs.restore("conv", skipped)
    assert pending_inputs.pending_ids("conv") == [older if index else newer]


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("neutralized", [True, None])
def test_dispatch_text_form_survives_restore(hold: bool, neutralized: bool | None) -> None:
    older = pending_inputs.record("conv", [_text_block("Hello")], text_neutralized=neutralized)
    if neutralized is not None:
        pending_inputs.set_text_neutralized("conv", older, neutralized)
    drained = pending_inputs.resolve_oldest("conv", hold=hold)
    assert drained is not None and drained.text_neutralized is neutralized
    pending_inputs.restore("conv", drained)
    pending_inputs.record("conv", [_text_block("hello")])

    match = pending_inputs.resolve_matching_text("conv", "hello", text_normalizer=str.lower)

    assert match.matched is not None and match.matched.pending_id == older


@pytest.mark.parametrize("attachments", [False, True])
def test_dispatch_keeps_commands_raw_unless_attachments_make_them_prompts(
    attachments: bool,
) -> None:
    content = [_text_block("/help <omnigent-project-instructions>")]
    if attachments:
        content.append({"type": "input_image", "image_url": "https://example.com/image.png"})
    pending_id = pending_inputs.record("conv", content)
    pending_inputs.set_text_neutralized("conv", pending_id, True)

    drained = pending_inputs.resolve_oldest("conv")

    assert drained is not None and drained.text_neutralized is attachments


@pytest.mark.parametrize(
    ("length", "block_count", "neutralized", "form"),
    [
        (4095, 2, True, True),
        (4096, 2, True, None),
        (4097, 2, True, None),
        (4097, 2, False, False),
        (0, 16, True, True),
        (0, 17, True, None),
        (0, 1024, True, None),
    ],
)
def test_dispatch_bounds_classification_across_text_blocks(
    monkeypatch: pytest.MonkeyPatch,
    length: int,
    block_count: int,
    neutralized: bool,
    form: bool | None,
) -> None:
    scanned: list[int] = []
    classify = pending_inputs.is_command_text

    def classify_text(text: str, *, claude_commands: bool) -> bool:
        scanned.append(len(text))
        return classify(text, claude_commands=claude_commands)

    monkeypatch.setattr(pending_inputs, "is_command_text", classify_text)
    attachments = Mock(wraps=pending_inputs._attachment_count)
    monkeypatch.setattr(pending_inputs, "_attachment_count", attachments)
    content = [
        _text_block("x" * (length // 2)),
        {"type": "text", "text": "x" * (length - length // 2)},
        *[_text_block("") for _ in range(block_count - 2)],
    ]
    pending_id = pending_inputs.record("conv", content)
    pending_inputs.set_text_neutralized("conv", pending_id, neutralized)

    drained = pending_inputs.resolve_oldest("conv")

    assert scanned == ([length + block_count - 1] if form is True else [])
    assert attachments.call_count == (1 if form is True else 0)
    assert drained is not None and drained.text_neutralized is form


class _RecordingLock:
    """Delegates to the queue lock and records the thread taking it."""

    def __init__(self, lock: Any) -> None:
        self._inner = lock
        self.takers: list[threading.Thread] = []

    def __enter__(self) -> bool:
        self.takers.append(threading.current_thread())
        return self._inner.__enter__()

    def __exit__(self, *exc_info: object) -> None:
        self._inner.__exit__(*exc_info)


def test_an_entry_queued_while_its_echo_is_prepared_is_left_for_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inputs queue before dispatch, so one queued after the echo arrived isn't its source."""
    threads: list[threading.Thread] = []

    def normalizer(text: str) -> str:
        threads.append(threading.current_thread())
        return text

    older = pending_inputs.record("conv_a", [_text_block("Older.")])
    snapshot = pending_inputs.echo_snapshot("conv_a", normalizer)
    # The loop also takes the queue lock, so the worker must never wait on it.
    lock = _RecordingLock(pending_inputs._lock)
    monkeypatch.setattr(pending_inputs, "_lock", lock)
    with ThreadPoolExecutor(1) as pool:
        worker, forms = pool.submit(
            lambda: (threading.current_thread(), pending_inputs.prepare_echo(snapshot, "Ship it."))
        ).result()
    assert worker in threads and worker not in lock.takers
    monkeypatch.undo()
    late = pending_inputs.record("conv_a", [_text_block("Ship it.")])
    threads.clear()
    matched = pending_inputs.resolve_matching_text(
        "conv_a", "Ship it.", hold=True, text_normalizer=normalizer, echo_forms=forms
    )

    assert matched.matched is None
    assert pending_inputs.pending_ids("conv_a") == [older, late]
    # The older entry's form, computed by the worker, was stored rather than recomputed.
    assert threads == []


def test_resolve_matching_text_leaves_entries_when_no_text_matches() -> None:
    """A direct Kiro TUI prompt must not consume unrelated web pending entries."""
    first = pending_inputs.record("conv_a", [_text_block("web input")])

    drained = pending_inputs.resolve_matching_text("conv_a", "typed in terminal")

    assert drained.matched is None
    assert drained.skipped == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [first]


def test_resolve_matching_text_does_not_match_on_unanchored_suffix() -> None:
    """A short pending entry must not be matched by an unrelated prompt that
    merely ends with its text (e.g. queued "ok" vs. an accepted "...still ok"),
    or that entry's file attachments would be merged into the wrong message."""
    short_entry = pending_inputs.record(
        "conv_a", [_text_block("ok"), {"type": "input_image", "url": "img://1"}]
    )

    drained = pending_inputs.resolve_matching_text("conv_a", "Let's continue - ok")

    assert drained.matched is None
    assert drained.skipped == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [
        short_entry
    ]


def test_resolve_removes_entry_idempotently() -> None:
    """
    :func:`resolve` drops an entry by id (forward-failed rollback).

    When the runner forward fails the route rolls back the record so a
    never-delivered message leaves no ghost bubble. Asserts the entry
    is removed and a second resolve of the same id is a harmless no-op.
    """
    keep = pending_inputs.record("conv_a", [_text_block("keep")])
    drop = pending_inputs.record("conv_a", [_text_block("drop")])

    dropped = pending_inputs.resolve("conv_a", drop)
    assert dropped is not None
    assert (dropped.pending_id, dropped.content) == (drop, [_text_block("drop")])
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [keep]
    # Idempotent — resolving an already-removed id does nothing and returns None.
    assert pending_inputs.resolve("conv_a", drop) is None
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [keep]

    # A late duplicate acknowledgement must not remove a newer attempt at the same stable id.
    original = pending_inputs.record("conv_a", [_text_block("retry")], stable_id="a" * 32)
    attempt = str(
        pending_inputs.delivery_attributes_for("conv_a", original)["delivery_attempt_id"]
    )
    assert pending_inputs.resolve("conv_a", original) is not None
    replacement = pending_inputs.record("conv_a", [_text_block("retry")], stable_id="a" * 32)
    assert replacement == original
    before = pending_inputs.snapshot_for("conv_a")
    assert pending_inputs.resolve("conv_a", original, delivery_attempt_id=attempt) is None
    assert pending_inputs.snapshot_for("conv_a") == before
    current = str(
        pending_inputs.delivery_attributes_for("conv_a", replacement)["delivery_attempt_id"]
    )
    assert current != attempt
    assert pending_inputs.resolve("conv_a", replacement, delivery_attempt_id=current) is not None
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [keep]


def test_entries_are_scoped_per_conversation() -> None:
    """
    One conversation's pending messages never leak into another's.

    A multi-user server holds many sessions in the same process; a
    snapshot for conv B must never replay conv A's queued bubble.
    """
    a = pending_inputs.record("conv_a", [_text_block("for a")])
    pending_inputs.record("conv_b", [_text_block("for b")])

    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [a]
    # conv_b's snapshot doesn't contain conv_a's entry.
    assert all(e["pending_id"] != a for e in pending_inputs.snapshot_for("conv_b"))


def test_created_by_round_trips_through_drain() -> None:
    """
    :func:`resolve_oldest` returns the ``created_by`` stored at record time.

    The persist site applies the drained author to the ``NewConversationItem``
    so ``session.input.consumed`` broadcasts the correct identity to all
    clients. A failure here means collaborators (who never saw the optimistic
    bubble) receive ``created_by=None`` and the author label never appears for
    them on the committed message.
    """
    pending_inputs.record(
        "conv_a", [_text_block("alice's message")], created_by="alice@example.com"
    )

    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None
    assert drained.created_by == "alice@example.com"


def test_created_by_none_when_not_provided() -> None:
    """
    Entries recorded without ``created_by`` drain with ``None``.

    Covers callers that don't provide an author (e.g. pre-attribution
    code or unknown actor). The persist site guards on ``drained.created_by
    is not None`` before applying it, so ``None`` is a safe no-op.
    """
    pending_inputs.record("conv_a", [_text_block("anonymous")])

    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None
    assert drained.created_by is None


def test_created_by_in_snapshot() -> None:
    """
    :func:`snapshot_for` includes ``created_by`` when present.

    A collaborator who reconnects while a message is still in-flight
    re-hydrates the optimistic bubble from the snapshot. Without
    ``created_by`` in the snapshot payload the frontend cannot stamp
    the correct author on the bubble; the collaborator would either see
    their own email (wrong) or no label at all.
    """
    pending_inputs.record("conv_a", [_text_block("hi")], created_by="alice@example.com")

    snap = pending_inputs.snapshot_for("conv_a")
    assert len(snap) == 1
    assert snap[0]["created_by"] == "alice@example.com"


def test_created_by_absent_from_snapshot_when_none() -> None:
    """
    ``created_by`` is omitted from the snapshot dict when not set.

    Keeps the wire payload backward-compatible: clients that pre-date
    this field see no unknown key rather than an explicit ``null``.
    """
    pending_inputs.record("conv_a", [_text_block("hi")])

    snap = pending_inputs.snapshot_for("conv_a")
    assert "created_by" not in snap[0]


def test_stale_entries_evicted_after_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A never-drained entry is evicted once it ages past the TTL.

    This is the ghost-cleanup backstop for a message the vendor TUI
    never accepted (runner crash, dropped keystrokes): with no matching
    persist to drain it, it must not replay forever. Drive the clock via
    the ``_now`` seam so no real sleep is needed.

    Asserts the entry is present just under the TTL and gone just over
    it. A failure means eviction never fires (permanent ghost bubble)
    or fires too eagerly (a slow-but-valid round-trip loses its bubble).
    """
    clock = {"t": 1000.0}
    # Patch the module's own _now seam (not time.monotonic globally) so
    # only this index sees the advanced clock — see testing rule 14.
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])

    pid = pending_inputs.record("conv_a", [_text_block("ghost")])

    # Just under the TTL: a slow transcript round-trip still finds it.
    clock["t"] = 1000.0 + pending_inputs._TTL_S - 0.1
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [pid]

    # Past the TTL: the lazy sweep on the next access evicts the ghost.
    clock["t"] = 1000.0 + pending_inputs._TTL_S + 0.1
    assert pending_inputs.snapshot_for("conv_a") == []


def test_runner_hold_reports_renew_only_the_held_entrys_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock[0])
    stable_id = "a" * 32
    held = pending_inputs.record("conv", [_text_block("held")], stable_id=stable_id)
    pending_inputs.record("conv", [_text_block("idle")])
    assert pending_inputs.seconds_since_delivery_held("conv", held) is None

    clock[0] += pending_inputs._TTL_S - 1
    assert pending_inputs.mark_delivery_held("conv", stable_id) == held
    clock[0] += 2
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv")] == [held]
    assert pending_inputs.seconds_since_delivery_held("conv", held) == 2

    clock[0] += pending_inputs._TTL_S
    assert pending_inputs.snapshot_for("conv") == []
    assert pending_inputs.mark_delivery_held("conv", stable_id) is None


def test_heartbeat_renewal_is_metadata_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A heartbeat renews live queued leases without evicting or refreshing others.

    Renewal leaves expired entries to the eviction paths and does not refresh a
    cancelled entry, which must expire on its own lease. The index dict is read
    directly because every public reader already hides expired entries.
    """
    clock = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock[0])
    stale = pending_inputs.record("conv", [_text_block("stale")])
    clock[0] += 100
    cancelled = pending_inputs.record("conv", [_text_block("cancelled")], stable_id="c" * 32)
    pending_inputs.mark_interrupted("conv", [cancelled])
    clock[0] += 500
    live = pending_inputs.record("conv", [_text_block("live")])

    clock[0] += 1  # stale is 601 s old, cancelled 501 s, live 1 s
    pending_inputs.renew_queued("conv")
    assert set(pending_inputs._pending["conv"]) == {stale, cancelled, live}

    clock[0] += pending_inputs._TTL_S  # cancelled 1101 s old: expired unless renewal refreshed it
    assert pending_inputs.pending_id_for_stable_id("conv", "c" * 32) is None
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv")] == [live]


@pytest.mark.parametrize(
    "text,stage,interrupted,retained",
    [
        ("!ls", "forward_accepted", False, True),
        ("!ls", "native_turn_started", False, True),
        ("!ls", "native_turn_completed", False, True),
        ("!ls", "native_turn_failed", False, True),
        ("!ls", "native_turn_cancelled", False, False),
        ("!ls", "forward_requested", False, False),
        ("plain prompt", "forward_accepted", False, False),
        ("!ls", "forward_accepted", True, False),
    ],
)
def test_only_forwarded_uncancelled_shells_survive_pending_ttl(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    stage: str,
    interrupted: bool,
    retained: bool,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    pid = pending_inputs.record("conv_a", [_text_block(text)], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_requested")
    if stage == "forward_accepted":
        pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    elif stage.startswith("native_turn_"):
        pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage=stage)  # type: ignore[arg-type]
    if interrupted:
        pending_inputs.mark_interrupted("conv_a", [pid])
    now[0] += pending_inputs._TTL_S + 1
    assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == (
        pid if retained else None
    )
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    assert pending_inputs.pending_ids("conv_a") == []
    assert pending_inputs.resolve_oldest("conv_a") is None
    if retained:
        # A later prompt must not drain correlation retained for a shell mirror.
        later = pending_inputs.record("conv_a", [_text_block("next prompt")])
        matched = pending_inputs.resolve_matching_text("conv_a", "next prompt")
        assert matched.matched is not None and matched.matched.pending_id == later
        assert matched.skipped == [] and matched.uncertain == []
        assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == pid
        # A retry remains the same logical submission even after its active lease.
        assert pending_inputs.record("conv_a", [_text_block(text)], stable_id="a" * 32) == pid
        shell = pending_inputs.resolve_shell_command("conv_a", "ls")
        assert shell is not None and shell.pending_id == pid


@pytest.mark.parametrize("hold", [False, True])
def test_shell_failure_and_rollback_do_not_reactivate_retained_correlation(
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    first = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    second = pending_inputs.record("conv_a", [_text_block("!pwd")], stable_id="b" * 32)
    pending_inputs.mark_delivery_stage("conv_a", first, "forward_accepted")
    pending_inputs.mark_delivery_stage("conv_a", second, "forward_accepted")
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_failed")
    assert pending_inputs.has_pending("conv_a")
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]
    assert pending_inputs.pending_ids("conv_a") == [second]
    # A delayed progress/acceptance report cannot undo terminal evidence.
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_started")
    pending_inputs.mark_delivery_stage("conv_a", first, "forward_accepted")
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]
    drained = pending_inputs.resolve_shell_command("conv_a", "ls", hold=hold)
    assert drained is not None and drained.pending_id == first
    now[0] += pending_inputs._TTL_S + 1
    pending_inputs.restore("conv_a", drained)
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    assert pending_inputs.pending_ids("conv_a") == []
    assert pending_inputs.resolve_oldest("conv_a") is None
    replay = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert replay is not None and replay.pending_id == first


def test_retired_shell_correlation_does_not_make_a_later_skip_look_back_to_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed shell kept only for correlation is not an input the next prompt queued behind."""
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    monkeypatch.setattr(pending_inputs.time, "time", lambda: now[0])
    shell = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", shell, "forward_accepted")
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_failed")
    now[0] += 120.0
    prompt = pending_inputs.record("conv_a", [_text_block("ordinary prompt")], stable_id="b" * 32)
    pending_inputs.mark_delivery_stage("conv_a", prompt, "forward_accepted")
    pending_inputs.record("conv_a", [_text_block("later prompt")], stable_id="c" * 32)

    match = pending_inputs.resolve_matching_text("conv_a", "later prompt")
    [skipped] = match.skipped
    attrs = pending_inputs.missing_native_record_attributes(
        pending_inputs.classify_missing_native_record(skipped)
    )

    assert skipped.pending_id == prompt
    assert attrs["queued_behind"] == 0
    assert attrs["predecessor_gap_ms"] == 120_000
    assert attrs["trigger"] == "other"


def test_interrupted_predecessor_does_not_make_a_later_skip_back_to_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An input the person stopped is kept for reconciliation but is not a live predecessor."""
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    monkeypatch.setattr(pending_inputs.time, "time", lambda: now[0])
    stopped = pending_inputs.record("conv_a", [_text_block("stopped")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", stopped, "forward_accepted")
    pending_inputs.mark_interrupted("conv_a", [stopped])
    now[0] += 120.0
    prompt = pending_inputs.record("conv_a", [_text_block("idle prompt")], stable_id="b" * 32)
    pending_inputs.mark_delivery_stage("conv_a", prompt, "forward_accepted")
    pending_inputs.record("conv_a", [_text_block("later prompt")], stable_id="c" * 32)

    match = pending_inputs.resolve_matching_text("conv_a", "later prompt")
    [skipped] = match.skipped
    attrs = pending_inputs.missing_native_record_attributes(
        pending_inputs.classify_missing_native_record(skipped)
    )

    assert skipped.pending_id == prompt
    assert attrs["queued_behind"] == 0
    assert attrs["trigger"] == "other"


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("intervening_prompt", [False, True])
@pytest.mark.parametrize("elapsed_s", [0.0, 601.0])
def test_retired_shell_yields_to_live_identical_send(
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
    intervening_prompt: bool,
    elapsed_s: float,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    retired = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", retired, "forward_accepted")
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_failed")
    now[0] += elapsed_s
    prompt = (
        pending_inputs.record("conv_a", [_text_block("next prompt")])
        if intervening_prompt
        else None
    )
    live = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="b" * 32)
    pending_inputs.mark_delivery_stage("conv_a", live, "forward_accepted")

    matched = pending_inputs.resolve_matching_text("conv_a", "ls", shell_command=True, hold=hold)
    assert matched.matched is not None and matched.matched.pending_id == live
    assert matched.skipped == [] and matched.uncertain == []
    if hold:
        # An append in progress must not expose retired fallback to another mirror.
        assert pending_inputs.resolve_shell_command("conv_a", "ls") is None
        pending_inputs.restore("conv_a", matched.matched)
        replay = pending_inputs.resolve_shell_command("conv_a", "ls", hold=True)
        assert replay is not None and replay.pending_id == live
        pending_inputs.release("conv_a", replay)

    expected_pending = [prompt] if prompt is not None else []
    assert pending_inputs.pending_ids("conv_a") == expected_pending
    assert [
        entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")
    ] == expected_pending
    assert pending_inputs.has_pending("conv_a") is intervening_prompt
    assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == retired
    delayed = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert delayed is not None and delayed.pending_id == retired
    assert pending_inputs.pending_ids("conv_a") == expected_pending


@pytest.mark.parametrize("hold", [False, True])
def test_restoring_expired_shell_preserves_its_active_lease(
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    pid = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    drained = pending_inputs.resolve_shell_command("conv_a", "ls", hold=hold)
    assert drained is not None
    now[0] += pending_inputs._TTL_S + 1
    pending_inputs.restore("conv_a", drained)
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == pid


def test_shell_failure_during_held_append_survives_restore() -> None:
    pid = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    drained = pending_inputs.resolve_shell_command("conv_a", "ls", hold=True)
    assert drained is not None
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_failed")
    pending_inputs.restore("conv_a", drained)
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    mirrored = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert mirrored is not None and mirrored.pending_id == pid


def test_shell_turn_completion_only_confirms_terminal_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    pid = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    # Claude completes the runner turn after typing, before queued execution.
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_completed")
    assert pending_inputs.has_pending("conv_a")
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [pid]
    now[0] += pending_inputs._TTL_S + 1
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    mirrored = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert mirrored is not None and mirrored.pending_id == pid


def test_restore_returns_a_drained_entry_to_the_front() -> None:
    """A restored entry reclaims the head of the FIFO.

    Compensation for a drain whose persist deduplicated (the entry
    belongs to the NEXT user message): the entry was the oldest when
    drained, so it must come back ahead of everything queued after it.
    """
    first = pending_inputs.record("conv_r", [_text_block("first")], origin="loop")
    second = pending_inputs.record("conv_r", [_text_block("second")])

    drained = pending_inputs.resolve_oldest("conv_r")
    assert drained is not None and drained.pending_id == first

    pending_inputs.restore("conv_r", drained)
    order = [e["pending_id"] for e in pending_inputs.snapshot_for("conv_r")]
    assert order == [first, second]

    # The restored entry drains again as the oldest, with what sent it intact.
    redrained = pending_inputs.resolve_oldest("conv_r")
    assert redrained is not None and (redrained.pending_id, redrained.origin) == (first, "loop")


def test_interrupted_flag_survives_nonheld_resolve_and_restore() -> None:
    """A removed interrupted entry remains hidden after compensation restores it."""
    cancelled = pending_inputs.record("conv_restore", [_text_block("cancelled")])
    pending_inputs.mark_interrupted("conv_restore", [cancelled])

    drained = pending_inputs.resolve("conv_restore", cancelled)
    assert drained is not None and drained.interrupted is True

    pending_inputs.restore("conv_restore", drained)

    assert pending_inputs.snapshot_for("conv_restore") == []
    assert pending_inputs.has_pending("conv_restore") is False
    later = pending_inputs.record("conv_restore", [_text_block("later")])
    matched = pending_inputs.resolve_matching_text("conv_restore", "later")
    assert matched.matched is not None and matched.matched.pending_id == later
    assert matched.skipped == []
    assert [entry.pending_id for entry in matched.uncertain] == [cancelled]


def test_interrupted_flag_survives_ttl_eviction_of_held_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TTL-evicted held interrupted entry stays hidden when reconstructed."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])

    cancelled = pending_inputs.record("conv_ttl_restore", [_text_block("cancelled")])
    pending_inputs.mark_interrupted("conv_ttl_restore", [cancelled])
    held = pending_inputs.resolve_matching_text("conv_ttl_restore", "cancelled", hold=True)
    assert held.matched is not None and held.matched.interrupted is True

    clock["t"] += pending_inputs._TTL_S + 0.1
    assert pending_inputs.snapshot_for("conv_ttl_restore") == []

    pending_inputs.restore("conv_ttl_restore", held.matched)

    assert pending_inputs.snapshot_for("conv_ttl_restore") == []
    assert pending_inputs.has_pending("conv_ttl_restore") is False
    later = pending_inputs.record("conv_ttl_restore", [_text_block("later")])
    matched = pending_inputs.resolve_matching_text("conv_ttl_restore", "later")
    assert matched.matched is not None and matched.matched.pending_id == later
    assert matched.skipped == []
    assert [entry.pending_id for entry in matched.uncertain] == [cancelled]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("matched", [False, True])
def test_title_preference_survives_drain_and_restore(enabled: bool, matched: bool) -> None:
    content = [{"type": "input_text", "text": "investigate timeout"}]
    pending_inputs.record("conv_title", content, background_titles_enabled=enabled)
    drained = (
        pending_inputs.resolve_matching_text("conv_title", "investigate timeout").matched
        if matched
        else pending_inputs.resolve_oldest("conv_title")
    )
    assert drained is not None
    assert drained.background_titles_enabled is enabled
    pending_inputs.restore("conv_title", drained)
    restored = pending_inputs.resolve_oldest("conv_title")
    assert restored is not None
    assert restored.background_titles_enabled is enabled


def test_has_pending_tracks_parked_messages() -> None:
    assert pending_inputs.has_pending("conv_hp") is False
    pending_id = pending_inputs.record("conv_hp", [_text_block("hello")])
    assert pending_inputs.has_pending("conv_hp") is True
    pending_inputs.resolve("conv_hp", pending_id)
    assert pending_inputs.has_pending("conv_hp") is False


def test_record_with_same_stable_id_returns_existing_pending_id() -> None:
    """A retry POST carrying the same stable_id does not create a new entry."""
    stable = "ab" * 16
    first = pending_inputs.record("conv_dedup", [_text_block("hi")], stable_id=stable)
    second = pending_inputs.record("conv_dedup", [_text_block("hi")], stable_id=stable)
    assert first == second
    # Only one entry in the queue — the runner is not re-dispatched.
    assert len(pending_inputs.snapshot_for("conv_dedup")) == 1


def test_record_without_stable_id_always_creates_new_entry() -> None:
    """Messages without stable_id are never deduplicated."""
    first = pending_inputs.record("conv_nodedup", [_text_block("hello")])
    second = pending_inputs.record("conv_nodedup", [_text_block("hello")])
    assert first != second
    assert len(pending_inputs.snapshot_for("conv_nodedup")) == 2


def test_stable_id_dedup_scoped_per_conversation() -> None:
    """Same stable_id in different conversations does not collide."""
    stable = "cd" * 16
    id_a = pending_inputs.record("conv_scope_a", [_text_block("x")], stable_id=stable)
    id_b = pending_inputs.record("conv_scope_b", [_text_block("x")], stable_id=stable)
    assert id_a != id_b


@pytest.mark.parametrize("shell", [False, True])
def test_record_evicts_the_oldest_entry_beyond_the_per_conversation_cap(shell: bool) -> None:
    """The queue is bounded: recording past the cap drops the oldest entry."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    ids = []
    for i in range(cap + 2):
        pid = pending_inputs.record("conv_a", [_text_block(f"{'!' if shell else ''}m{i}")])
        if shell:
            pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
        ids.append(pid)

    snapshot = pending_inputs.snapshot_for("conv_a")

    assert len(snapshot) == cap
    assert [entry["pending_id"] for entry in snapshot] == ids[2:]


def test_held_entries_keep_their_slot_while_the_queue_refills() -> None:
    """A drain with ``hold`` leaves the entry in place; refilling evicts unheld ones only."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    ids = [pending_inputs.record("conv_a", [_text_block(f"m{i}")]) for i in range(cap)]

    held = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert held is not None and held.pending_id == ids[0]
    # Other drains skip the held entry.
    assert pending_inputs.resolve_matching_text("conv_a", "m0").matched is None
    newer = [pending_inputs.record("conv_a", [_text_block(f"n{i}")]) for i in range(2)]
    # Only unheld entries count against the cap: one refill fits, the second
    # evicts the oldest UNHELD entry; the held head is still first.
    after_refill = [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")]
    assert after_refill == [ids[0], *ids[2:], *newer]
    assert len(after_refill) == cap + 1

    pending_inputs.restore("conv_a", held)

    restored = [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")]
    assert restored == after_refill
    assert pending_inputs.resolve_oldest("conv_a") is not None  # unheld again


def test_release_drops_a_held_entry() -> None:
    """Settling a held entry removes it; releasing twice is harmless."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    held = pending_inputs.resolve_matching_text("conv_a", "first", hold=True)
    assert held.matched is not None and held.matched.pending_id == first
    pending_inputs.release("conv_a", held.matched)
    pending_inputs.release("conv_a", held.matched)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]


def test_resolve_matching_text_drops_only_generated_leading_markers() -> None:
    """A message with a file block matches behind its generated marker; typed text is kept."""
    with_image = pending_inputs.record(
        "conv_a", [{"type": "input_image", "url": "img://1"}, _text_block("look at this")]
    )
    literal = pending_inputs.record("conv_a", [_text_block("explain [Attached: example]")])

    first = pending_inputs.resolve_matching_text(
        "conv_a", "[Attached: /tmp/x.png]\n\nlook at this"
    )
    second = pending_inputs.resolve_matching_text("conv_a", "explain [Attached: example]")

    assert first.matched is not None and first.matched.pending_id == with_image
    assert first.skipped == []
    assert second.matched is not None and second.matched.pending_id == literal
    assert second.skipped == []
    assert pending_inputs.snapshot_for("conv_a") == []


def test_record_keeps_a_new_entry_when_every_other_entry_is_held() -> None:
    """A fresh record is never the eviction victim, even with the whole cap held."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    ids = [pending_inputs.record("conv_a", [_text_block(f"m{i}")]) for i in range(cap)]
    held = pending_inputs.resolve_matching_text("conv_a", f"m{cap - 1}", hold=True)
    assert held.matched is not None and len(held.skipped) == cap - 1

    newest = pending_inputs.record("conv_a", [_text_block("newest")])

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [
        *ids,
        newest,
    ]
    found = pending_inputs.resolve_matching_text("conv_a", "newest")
    assert found.matched is not None and found.matched.pending_id == newest


def test_resolve_matching_text_prefers_an_exact_match_over_marker_stripping() -> None:
    """Two messages differing only in a typed leading marker stay distinct."""
    first = pending_inputs.record("conv_a", [_text_block("[Attached: literal-a] same")])
    second = pending_inputs.record("conv_a", [_text_block("[Attached: literal-b] same")])

    drained = pending_inputs.resolve_matching_text("conv_a", "[Attached: literal-b] same")

    assert drained.matched is not None and drained.matched.pending_id == second
    assert [entry.pending_id for entry in drained.skipped] == [first]


def test_resolve_matching_text_keeps_a_typed_marker_distinct_from_a_generated_one() -> None:
    """A typed ``[Attached: …]`` phrase never stands in for the executor's marker line."""
    typed = pending_inputs.record("conv_a", [_text_block("[Attached: literal] same")])
    with_image = pending_inputs.record(
        "conv_a", [{"type": "input_image", "url": "img://1"}, _text_block("same")]
    )

    drained = pending_inputs.resolve_matching_text("conv_a", "[Attached: /tmp/x.png]\n\nsame")

    assert drained.matched is not None and drained.matched.pending_id == with_image
    assert [entry.pending_id for entry in drained.skipped] == [typed]


def test_resolve_matching_text_identical_texts_drain_in_queue_order() -> None:
    """Identical texts are indistinguishable, so the oldest one takes the mirror."""
    first = pending_inputs.record("conv_a", [_text_block("yes")])
    second = pending_inputs.record("conv_a", [_text_block("yes")])

    drained = pending_inputs.resolve_matching_text("conv_a", "yes")

    assert drained.matched is not None and drained.matched.pending_id == first
    assert drained.skipped == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]


def test_resolve_matching_text_reports_at_most_a_cap_of_skipped_entries() -> None:
    """A drain surfaces at most a cap's worth of skipped entries and leaves the rest queued."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    first_wave = [pending_inputs.record("conv_a", [_text_block(f"a{i}")]) for i in range(cap)]
    held = pending_inputs.resolve_matching_text("conv_a", f"a{cap - 1}", hold=True)
    assert held.matched is not None
    second_wave = [pending_inputs.record("conv_a", [_text_block(f"b{i}")]) for i in range(cap)]
    # The append failed: everything is unheld again, twice the cap in queue order.
    for entry in [*held.skipped, held.matched]:
        pending_inputs.restore("conv_a", entry)
    assert len(pending_inputs.snapshot_for("conv_a")) == 2 * cap

    drained = pending_inputs.resolve_matching_text("conv_a", f"b{cap - 1}")

    assert drained.matched is not None and drained.matched.pending_id == second_wave[-1]
    assert [entry.pending_id for entry in drained.skipped] == first_wave
    remaining = [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")]
    assert remaining == second_wave[:-1]


def test_pending_id_for_stable_id_finds_only_live_entries() -> None:
    """
    A queued entry is found by the web client's stable id so a resend can be
    answered without a second forward; a settled or unknown id finds nothing.
    """
    stable_id = "7f3a9c1e5b2d4f6a8c0e1d2b3a4f5c6d"
    content = [{"type": "input_text", "text": "hello"}]
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) is None

    pending_id = pending_inputs.record("conv_a", content, stable_id=stable_id)
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) == pending_id
    # Scoped to the conversation and to entries that carry a stable id.
    assert pending_inputs.pending_id_for_stable_id("conv_b", stable_id) is None
    pending_inputs.record("conv_a", content)
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) == pending_id

    pending_inputs.resolve("conv_a", pending_id)
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) is None


def test_mark_uncertain_keeps_jumped_over_entries_out_of_the_undelivered_set() -> None:
    """Entries queued during a positional drain are later drained as uncertain, not skipped."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    # A reformatted mirror matched nothing and drained the oldest entry.
    drained = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert drained is not None and drained.pending_id == first
    pending_inputs.mark_uncertain("conv_a")
    pending_inputs.release("conv_a", drained)
    third = pending_inputs.record("conv_a", [_text_block("third")])

    matched = pending_inputs.resolve_matching_text("conv_a", "third")

    assert matched.matched is not None and matched.matched.pending_id == third
    assert matched.skipped == []
    assert [entry.pending_id for entry in matched.uncertain] == [second]
    assert pending_inputs.snapshot_for("conv_a") == []


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("uncertain", [False, True])
def test_restoring_a_removed_entry_preserves_its_missing_record_disposition(
    hold: bool, uncertain: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An eviction or non-held drain must not turn an ambiguous receipt into a loss."""
    now = [100.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    first = pending_inputs.record("conv_a", [_text_block("first")])
    if uncertain:
        pending_inputs.mark_uncertain("conv_a")
    drained = pending_inputs.resolve_oldest("conv_a", hold=hold)
    assert drained is not None
    if hold:
        now[0] += pending_inputs._TTL_S + 1
    assert pending_inputs.snapshot_for("conv_a") == []

    pending_inputs.restore("conv_a", drained)
    later = pending_inputs.record("conv_a", [_text_block("later")])
    matched = pending_inputs.resolve_matching_text("conv_a", "later")

    assert matched.matched is not None and matched.matched.pending_id == later
    assert [entry.pending_id for entry in matched.uncertain] == ([first] if uncertain else [])
    assert [entry.pending_id for entry in matched.skipped] == ([] if uncertain else [first])
    assert pending_inputs.snapshot_for("conv_a") == []


def test_pending_ids_lists_queued_unheld_entries_in_queue_order() -> None:
    """The interrupt route reads the queue before it forwards the Stop."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])
    assert pending_inputs.pending_ids("conv_a") == [first, second]
    assert pending_inputs.pending_ids("conv_other") == []

    # An entry a persist in progress holds is already being mirrored.
    held = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert held is not None and held.pending_id == first
    assert pending_inputs.pending_ids("conv_a") == [second]


def test_interrupted_entry_jumped_over_by_a_later_match_is_uncertain_not_skipped() -> None:
    """A message the person cancelled with Stop must not be recorded as undelivered.

    The agent may never record it, so the next match that jumps over it would
    turn it into a ``native_prompt_not_recorded`` error. It drains quietly in
    ``uncertain`` instead; an unflagged lost message still comes back ``skipped``.
    """
    lost = pending_inputs.record("conv_a", [_text_block("lost")], created_by="a@example.com")
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    later = pending_inputs.record("conv_a", [_text_block("later")])

    pending_inputs.mark_interrupted("conv_a", [cancelled])
    matched = pending_inputs.resolve_matching_text("conv_a", "later")

    assert matched.matched is not None and matched.matched.pending_id == later
    assert [entry.pending_id for entry in matched.skipped] == [lost]
    assert [entry.pending_id for entry in matched.uncertain] == [cancelled]
    assert matched.uncertain[0].content == [_text_block("cancelled")]
    assert pending_inputs.pending_ids("conv_a") == []


def test_interrupted_entry_matched_by_its_own_text_drains_as_matched() -> None:
    """The race where the agent did record the message before the Stop landed.

    An exact text match on the flagged entry itself is the message arriving, so
    it drains like any other and the receipt names it.
    """
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")], stable_id="ab" * 16)
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained = pending_inputs.resolve_matching_text("conv_a", "cancelled")

    assert drained.matched is not None and drained.matched.pending_id == cancelled
    assert drained.matched.stable_id == "ab" * 16
    assert drained.skipped == []
    assert drained.uncertain == []
    assert pending_inputs.pending_ids("conv_a") == []


def test_resolve_matching_text_prefers_a_live_resend_over_an_interrupted_twin() -> None:
    """Stop, then resend the same text: the resend takes the mirror.

    The agent recorded the resend, not the cancelled copy. Matching the cancelled
    one first would leave the resend queued, to be called lost at the next match.
    """
    cancelled = pending_inputs.record("conv_a", [_text_block("continue")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    resend = pending_inputs.record("conv_a", [_text_block("continue")])

    drained = pending_inputs.resolve_matching_text("conv_a", "continue")

    assert drained.matched is not None and drained.matched.pending_id == resend
    # The cancelled twin drains quietly without shadowing the live resend.
    assert [entry.pending_id for entry in drained.uncertain] == [cancelled]
    assert drained.skipped == []
    assert pending_inputs.pending_ids("conv_a") == []


@pytest.mark.parametrize("with_attachment", [False, True])
def test_delayed_interrupted_echo_does_not_skip_a_live_message_before_a_resend(
    with_attachment: bool,
) -> None:
    content = [_text_block("continue")]
    mirror = "continue"
    if with_attachment:
        content.insert(0, {"type": "input_image", "url": "img://1"})
        mirror = "[Attached: /tmp/x.png]\n\ncontinue"
    cancelled = pending_inputs.record("conv_a", content)
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    other = pending_inputs.record("conv_a", [_text_block("something else")])
    resend = pending_inputs.record("conv_a", content)

    delayed = pending_inputs.resolve_matching_text("conv_a", mirror)

    assert delayed.matched is not None and delayed.matched.pending_id == cancelled
    assert delayed.skipped == [] and delayed.uncertain == []
    assert pending_inputs.pending_ids("conv_a") == [other, resend]
    intervening = pending_inputs.resolve_matching_text("conv_a", "something else")
    assert intervening.matched is not None and intervening.matched.pending_id == other
    assert intervening.skipped == []
    latest = pending_inputs.resolve_matching_text("conv_a", mirror)
    assert latest.matched is not None and latest.matched.pending_id == resend
    assert latest.skipped == []
    assert pending_inputs.pending_ids("conv_a") == []


def test_resolve_matching_text_keeps_queue_order_when_the_first_twin_is_live() -> None:
    """The preference only reaches past a cancelled entry, not past a live one."""
    live = pending_inputs.record("conv_a", [_text_block("yes")])
    cancelled = pending_inputs.record("conv_a", [_text_block("yes")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained = pending_inputs.resolve_matching_text("conv_a", "yes")

    assert drained.matched is not None and drained.matched.pending_id == live
    assert drained.skipped == [] and drained.uncertain == []
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_resolve_matching_text_prefers_a_live_resend_behind_attachment_markers() -> None:
    """The marker-stripping pass makes the same choice as the exact pass."""
    image = {"type": "input_image", "url": "img://1"}
    mirror = "[Attached: /tmp/x.png]\n\nlook at this"
    cancelled = pending_inputs.record("conv_a", [image, _text_block("look at this")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    resend = pending_inputs.record("conv_a", [image, _text_block("look at this")])
    alone = pending_inputs.record("conv_b", [image, _text_block("look at this")])
    pending_inputs.mark_interrupted("conv_b", [alone])

    drained = pending_inputs.resolve_matching_text("conv_a", mirror)
    without_twin = pending_inputs.resolve_matching_text("conv_b", mirror)

    assert drained.matched is not None and drained.matched.pending_id == resend
    assert drained.skipped == []
    assert [entry.pending_id for entry in drained.uncertain] == [cancelled]
    # A cancelled entry with no live twin still matches: the agent did record it.
    assert without_twin.matched is not None and without_twin.matched.pending_id == alone


def test_mark_interrupted_leaves_entries_recorded_after_the_snapshot_alone() -> None:
    """A message sent right after Stop is a live one, not a cancelled one."""
    before_stop = pending_inputs.record("conv_a", [_text_block("before stop")])
    queued_at_stop = pending_inputs.pending_ids("conv_a")
    after_stop = pending_inputs.record("conv_a", [_text_block("after stop")])
    newest = pending_inputs.record("conv_a", [_text_block("newest")])

    pending_inputs.mark_interrupted("conv_a", queued_at_stop)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [
        after_stop,
        newest,
    ]
    matched = pending_inputs.resolve_matching_text("conv_a", "newest")
    assert matched.matched is not None and matched.matched.pending_id == newest
    # The post-Stop message is still reported lost if the agent never records it.
    assert [entry.pending_id for entry in matched.skipped] == [after_stop]
    assert [entry.pending_id for entry in matched.uncertain] == [before_stop]


def test_mark_interrupted_skips_held_and_unknown_entries() -> None:
    """Only entries still queued and unheld are flagged; anything else is ignored."""
    held = pending_inputs.record("conv_a", [_text_block("held")])
    queued = pending_inputs.record("conv_a", [_text_block("queued")])
    drained = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert drained is not None and drained.pending_id == held

    pending_inputs.mark_interrupted("conv_a", [held, queued, "pending_unknown"])
    pending_inputs.mark_interrupted("conv_unknown", [held, queued])
    # The held entry is being mirrored, so the Stop did not cancel it: if its
    # persist is rolled back it returns to the queue as an ordinary entry.
    pending_inputs.restore("conv_a", drained)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [held]
    assert pending_inputs.pending_ids("conv_a") == [held, queued]


def test_native_interrupt_cancels_only_inputs_the_agent_had_taken() -> None:
    """A turn interrupted outside web Stop cancels the steers it held, not later sends."""
    steered = pending_inputs.record("conv_a", [_text_block("steered")], stable_id="a" * 32)
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_completed")
    not_forwarded = pending_inputs.record("conv_a", [_text_block("not forwarded")])
    pending_inputs.mark_delivery_stage("conv_a", not_forwarded, "forward_accepted")
    # The runner started its turn but is still waiting to hand the input to the agent.
    waiting = pending_inputs.record("conv_a", [_text_block("waiting")], stable_id="b" * 32)
    pending_inputs.mark_lifecycle("conv_a", "b" * 32, stage="native_turn_started")
    later = pending_inputs.record("conv_a", [_text_block("later")])

    assert pending_inputs.mark_handed_off_interrupted("conv_a") == [steered]
    assert waiting in [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")]
    matched = pending_inputs.resolve_matching_text("conv_a", "later")

    assert matched.matched is not None and matched.matched.pending_id == later
    assert [entry.pending_id for entry in matched.uncertain] == [steered]
    # Input still on its way to the agent is reported lost if it never arrives.
    assert [entry.pending_id for entry in matched.skipped] == [not_forwarded, waiting]


def test_has_pending_and_snapshot_ignore_interrupted_entries() -> None:
    """A cancelled message neither keeps the session "working" nor redraws on reload."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    pending_inputs.mark_interrupted("conv_a", [first])
    assert pending_inputs.has_pending("conv_a") is True
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]

    pending_inputs.mark_interrupted("conv_a", [second])
    assert pending_inputs.has_pending("conv_a") is False
    assert pending_inputs.snapshot_for("conv_a") == []
    # Neither is dropped: both are still queued for a later match to settle.
    assert pending_inputs.pending_ids("conv_a") == [first, second]


def test_interrupted_flag_survives_a_held_drain_that_is_restored() -> None:
    """A persist that does not land puts the flagged entries back still flagged."""
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    later = pending_inputs.record("conv_a", [_text_block("later")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    held = pending_inputs.resolve_matching_text("conv_a", "later", hold=True)
    assert held.matched is not None and held.matched.pending_id == later
    assert [entry.pending_id for entry in held.uncertain] == [cancelled]
    for entry in reversed([*held.uncertain, held.matched]):
        pending_inputs.restore("conv_a", entry)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [later]
    again = pending_inputs.resolve_matching_text("conv_a", "later")
    assert again.skipped == []
    assert [entry.pending_id for entry in again.uncertain] == [cancelled]


def test_interrupted_entry_still_answers_a_stable_id_retry() -> None:
    """A client retry of a cancelled send is answered with its queued entry.

    A second forward would run the prompt the person cancelled.
    """
    stable_id = "cd" * 16
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")], stable_id=stable_id)
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) == cancelled
    assert pending_inputs.record("conv_a", [_text_block("cancelled")], stable_id=stable_id) == (
        cancelled
    )
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_resolve_oldest_skips_interrupted_entries() -> None:
    """A positional drain hands the mirror to a live entry, never to a cancelled one.

    Otherwise a message typed in the TUI would inherit the cancelled entry's
    attachments and author.
    """
    cancelled = pending_inputs.record(
        "conv_a", [_text_block("cancelled")], created_by="alice@example.com"
    )
    live = pending_inputs.record("conv_a", [_text_block("go on")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained = pending_inputs.resolve_oldest("conv_a", hold=True)

    assert drained is not None and drained.pending_id == live
    assert drained.created_by is None
    pending_inputs.release("conv_a", drained)
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_resolve_oldest_returns_none_when_only_interrupted_or_held_entries_remain() -> None:
    """With nothing live to guess at, the mirror is a plain committed message."""
    assert pending_inputs.resolve_oldest("conv_a") is None
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    live = pending_inputs.record("conv_a", [_text_block("live")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    taken = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert taken is not None and taken.pending_id == live

    assert pending_inputs.resolve_oldest("conv_a") is None
    assert pending_inputs.resolve_oldest("conv_a", hold=True) is None
    # Nothing was dropped: a failed persist puts the held entry back.
    pending_inputs.restore("conv_a", taken)
    again = pending_inputs.resolve_oldest("conv_a")
    assert again is not None and again.pending_id == live
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_draining_until_none_settles_live_entries_and_leaves_interrupted_ones() -> None:
    """The ``/clear`` loop ends at the cancelled entries, which stay hidden until the TTL."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    last = pending_inputs.record("conv_a", [_text_block("/clear")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained: list[str] = []
    while (entry := pending_inputs.resolve_oldest("conv_a")) is not None:
        drained.append(entry.pending_id)

    assert drained == [first, last]
    assert pending_inputs.pending_ids("conv_a") == [cancelled]
    assert pending_inputs.has_pending("conv_a") is False
    assert pending_inputs.snapshot_for("conv_a") == []


def test_interrupted_entries_expire_with_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled message nobody ever follows does not linger past the TTL."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    clock["t"] = 1000.0 + pending_inputs._TTL_S - 0.1
    assert pending_inputs.pending_ids("conv_a") == [cancelled]

    clock["t"] = 1000.0 + pending_inputs._TTL_S + 0.1
    assert pending_inputs.pending_ids("conv_a") == []


@pytest.mark.parametrize("command", ["/probe-cmd", "!git status", "exit", "QUIT", ":wq"])
def test_queued_command_recorded_after_a_plain_follow_up_is_not_lost(command: str) -> None:
    """
    A command queued before a plain prompt can be recorded after it, or never.

    Claude folds the plain prompt in at the next tool call but holds a "/" or
    "!" command until the turn ends; an exit word quits without a record. So
    the older entry is not known lost.
    """
    pending_inputs.record("conv", [_text_block(command)], stable_id="a" * 32)
    pending_inputs.record("conv", [_text_block("plain follow-up")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text("conv", "plain follow-up", claude_commands=True)

    assert match.matched is not None
    assert match.skipped == []
    [uncertain] = match.uncertain
    assert uncertain.content == [_text_block(command)]


@pytest.mark.parametrize(
    ("older", "claude_commands"),
    [
        ("first plain", True),
        ("exit the loop early", True),
        # Only Claude Code runs these itself; another harness records them in order.
        ("!git status", False),
        ("exit", False),
    ],
)
def test_queued_plain_prompt_recorded_after_a_later_one_is_still_lost(
    older: str, claude_commands: bool
) -> None:
    """A plain older entry jumped over is still reported as lost."""
    pending_inputs.record("conv", [_text_block(older)], stable_id="a" * 32)
    pending_inputs.record("conv", [_text_block("second plain")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text(
        "conv", "second plain", claude_commands=claude_commands
    )

    [skipped] = match.skipped
    assert skipped.content == [_text_block(older)]
    assert match.uncertain == []
