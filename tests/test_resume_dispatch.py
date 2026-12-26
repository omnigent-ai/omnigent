"""
Tests for :mod:`omnigent.resume_dispatch` — the top-level
``omnigent resume`` dispatcher.

The dispatcher's job is to translate the user's "take me back to
where I was" intent into the right wrapper call. The two important
properties under test are (a) we always preserve the Omnigent
conversation id end-to-end (no new id minted on resume) and (b)
claude-native conversations route to ``run_claude_native``,
everything else surfaces a clear redirect hint.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click
import httpx
import pytest

from omnigent import resume_dispatch


@pytest.fixture(autouse=True)
def ensured_backends(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """
    Stub the host-daemon start so a remote dispatch never spawns a daemon.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: Servers the dispatcher ensured a backend for, in call order.
    """
    ensured: list[str] = []

    def _ensure(server: str) -> str:
        ensured.append(server)
        return server

    monkeypatch.setattr("omnigent.cli._ensure_backend", _ensure)
    return ensured


# ── run_resume — top-level entry ──────────────────────────


def test_run_resume_picker_form_requires_server() -> None:
    """
    ``omnigent resume`` (no conv id, no --server) must fail loud.

    Without ``target`` we'd open the cross-agent picker; without
    ``--server`` we have no Omnigent endpoint to query. Starting an
    empty local server just for the picker would race with any
    other ``omnigent`` process the user has running, so we
    redirect via UsageError instead of silently doing it.
    """
    with pytest.raises(click.UsageError) as excinfo:
        resume_dispatch.run_resume(target=None, server=None)
    # Message names both ways out of the error: a conv id OR --server.
    assert "conv_" in str(excinfo.value)
    assert "--server" in str(excinfo.value)


def test_run_resume_picker_cancel_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Picker returns ``None`` (user pressed q / Enter on empty list)
    → dispatcher MUST return cleanly without calling
    ``run_claude_native``. A misroute that called the wrapper with
    ``session_id=None`` would silently create a fresh session the
    user explicitly chose not to create.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_pick_conversation_for_resume",
        lambda *, server: None,
    )
    invoked: list[str] = []

    def _fail_if_called(**kwargs: Any) -> None:
        """
        Marker for ``run_claude_native`` — fails the test if reached.

        :param kwargs: Wrapper kwargs (ignored).
        """
        del kwargs
        invoked.append("run_claude_native")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.run_claude_native",
        _fail_if_called,
    )

    resume_dispatch.run_resume(
        target=None,
        server="https://example.com",
    )
    # If the wrapper was invoked we'd see "run_claude_native" here —
    # which would be the silent-fresh-session bug.
    assert invoked == []


# ── _dispatch_by_runtime — id-known dispatch ──────────────


def test_dispatch_by_runtime_claude_native_remote_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
    ensured_backends: list[str],
) -> None:
    """
    Remote claude-native conv ⇒ ``run_claude_native(server=..., session_id=conv_id)``.

    The Omnigent conv id MUST be preserved as ``session_id`` (the
    wrapper's resume kwarg). A bug that passed ``None`` would mint a
    fresh session and the user would lose their prior context.
    Also asserts ``server`` carries through so the wrapper hits the
    right Omnigent server, and that the host daemon the wrapper attaches
    through is ensured before the wrapper runs.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_wrapper_label_remote",
        lambda *, server, conv_id: "claude-code-native-ui",
    )
    captured: dict[str, Any] = {}
    ensured_when_run: list[str] = []

    def _capture(**kwargs: Any) -> None:
        """
        Record the kwargs ``run_claude_native`` was called with.

        :param kwargs: Wrapper kwargs.
        """
        captured.update(kwargs)
        ensured_when_run.extend(ensured_backends)

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.run_claude_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="4e92b5a0c0ee6db3f874f9c4a3f855a5",
        server="https://example.com/",  # trailing slash — must be normalized
    )

    # session_id preserves the Omnigent conv id end-to-end.
    assert captured["session_id"] == "4e92b5a0c0ee6db3f874f9c4a3f855a5"
    # Trailing slash stripped — the wrapper expects a bare base URL.
    assert captured["server"] == "https://example.com"
    # No leaking claude args; the wrapper builds its own.
    assert captured["extra_args"] == ()
    # The host daemon was already ensured when the wrapper ran.
    assert ensured_when_run == ["https://example.com"]


def test_dispatch_by_runtime_opencode_native_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opencode-native resume routes through the seam to ``run_opencode_native``.

    Regression for the seam's coverage expansion: the old hand-written
    ``if native_agent.key == "<x>"`` chain covered 10 harnesses but *not*
    ``opencode``, so an opencode-native resume fell through to the Omnigent
    REPL and double-posted each turn (the same latent bug the chat-redirect
    path had). Routing through ``resolve_hook_for_key`` covers all 11; this
    pins that opencode now reaches its wrapper.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_wrapper_label_remote",
        lambda *, server, conv_id: "opencode-native-ui",
    )
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """
        Record the kwargs ``run_opencode_native`` was called with.

        :param kwargs: Wrapper kwargs.
        """
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.opencode_native.main.run_opencode_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="4e92b5a0c0ee6db3f874f9c4a3f855a5",
        server="https://example.com/",
    )

    assert captured["session_id"] == "4e92b5a0c0ee6db3f874f9c4a3f855a5"
    assert captured["server"] == "https://example.com"
    assert captured["extra_args"] == ()


def test_dispatch_by_runtime_codex_native_remote_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Remote codex-native conv ⇒ ``run_codex_native(server=..., session_id=conv_id)``.

    The Omnigent conv id must be preserved exactly like the
    claude-native path, but the runtime-specific passthrough kwarg is
    ``codex_args``.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_wrapper_label_remote",
        lambda *, server, conv_id: "codex-native-ui",
    )
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """
        Record the kwargs ``run_codex_native`` was called with.

        :param kwargs: Wrapper kwargs.
        """
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.codex_native.main.run_codex_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="4e92b5a0c0ee6db3f874f9c4a3f855a5",
        server="https://example.com/",
    )

    assert captured["session_id"] == "4e92b5a0c0ee6db3f874f9c4a3f855a5"
    assert captured["server"] == "https://example.com"
    assert captured["extra_args"] == ()


def test_dispatch_by_runtime_codex_native_local_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Local codex-native conv routes to ``run_codex_native``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_local_session_labels",
        lambda *, conv_id: {"omnigent.wrapper": "codex-native-ui"},
    )
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """
        Record the kwargs ``run_codex_native`` was called with.

        :param kwargs: Wrapper kwargs.
        :returns: None.
        """
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.codex_native.main.run_codex_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="415c9954e2fe4b9276083a4d2c66f689",
        server=None,
    )

    assert captured["session_id"] == "415c9954e2fe4b9276083a4d2c66f689"
    assert captured["server"] is None
    assert captured["extra_args"] == ()


def test_dispatch_by_runtime_kiro_native_remote_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remote kiro-native conv routes to ``run_kiro_native``."""
    monkeypatch.setattr(
        resume_dispatch,
        "_read_wrapper_label_remote",
        lambda *, server, conv_id: "kiro-native-ui",
    )
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.kiro_native.main.run_kiro_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="823dbd1aab969b5a813fac59bb977a77",
        server="https://example.com/",
    )

    assert captured["session_id"] == "823dbd1aab969b5a813fac59bb977a77"
    assert captured["server"] == "https://example.com"
    assert captured["extra_args"] == ()


def test_dispatch_by_runtime_antigravity_native_remote_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Remote antigravity-native conv ⇒ ``run_antigravity_native(server=..., session_id=...)``.

    The Omnigent conv id must be preserved exactly like the codex/claude
    paths, but the runtime-specific passthrough kwarg is
    ``antigravity_args``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_wrapper_label_remote",
        lambda *, server, conv_id: "antigravity-native-ui",
    )
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """
        Record the kwargs ``run_antigravity_native`` was called with.

        :param kwargs: Wrapper kwargs.
        :returns: None.
        """
        captured.update(kwargs)

    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.main.run_antigravity_native", _capture
    )

    resume_dispatch._dispatch_by_runtime(
        target="a8bcbee631c58ddb98fb5e3f54a1592a",
        server="https://example.com/",
    )

    assert captured["session_id"] == "a8bcbee631c58ddb98fb5e3f54a1592a"
    assert captured["server"] == "https://example.com"
    assert captured["extra_args"] == ()


def test_dispatch_by_runtime_antigravity_native_local_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Local antigravity-native conv routes to ``run_antigravity_native``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_local_session_labels",
        lambda *, conv_id: {"omnigent.wrapper": "antigravity-native-ui"},
    )
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """
        Record the kwargs ``run_antigravity_native`` was called with.

        :param kwargs: Wrapper kwargs.
        :returns: None.
        """
        captured.update(kwargs)

    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.main.run_antigravity_native", _capture
    )

    resume_dispatch._dispatch_by_runtime(
        target="e85224ee39457def1d20bcce5b74ed8c",
        server=None,
    )

    assert captured["session_id"] == "e85224ee39457def1d20bcce5b74ed8c"
    assert captured["server"] is None
    assert captured["extra_args"] == ()


def test_dispatch_by_runtime_claude_native_local_still_routes_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
    ensured_backends: list[str],
) -> None:
    """
    Local claude-native dispatch remains routed to ``run_claude_native``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_local_session_labels",
        lambda *, conv_id: {"omnigent.wrapper": "claude-code-native-ui"},
    )
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """
        Record the kwargs ``run_claude_native`` was called with.

        :param kwargs: Wrapper kwargs.
        :returns: None.
        """
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.run_claude_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="64a784c3aa907d1774f44313546947c6",
        server=None,
    )

    assert captured["session_id"] == "64a784c3aa907d1774f44313546947c6"
    assert captured["server"] is None
    assert captured["extra_args"] == ()
    assert ensured_backends == []


@pytest.mark.parametrize(
    "pasted",
    [
        "7e52264a6dc51b019fc572f221c81e72.",  # sentence-final period
        "`7e52264a6dc51b019fc572f221c81e72`",  # markdown backticks
        "'7e52264a6dc51b019fc572f221c81e72',",  # quoted list element
        "(7e52264a6dc51b019fc572f221c81e72)",  # parenthesized
    ],
)
def test_dispatch_by_runtime_accepts_id_with_paste_punctuation(
    monkeypatch: pytest.MonkeyPatch,
    pasted: str,
) -> None:
    """
    An id pasted with surrounding punctuation resolves — the lookup and
    the wrapper both receive the bare id it contains. Rejecting it (or
    worse, the raw ``StatementError`` traceback the ``Uuid16`` bind used
    to raise) would fail a command the user copied in good faith.
    """
    seen: dict[str, str] = {}

    def _label(*, conv_id: str) -> dict[str, str]:
        """Record the id the store lookup receives."""
        seen["conv_id"] = conv_id
        return {"omnigent.wrapper": "codex-native-ui"}

    monkeypatch.setattr(resume_dispatch, "_read_local_session_labels", _label)
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """Record the kwargs ``run_codex_native`` was called with."""
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.codex_native.main.run_codex_native", _capture)

    resume_dispatch._dispatch_by_runtime(target=pasted, server=None)

    assert seen["conv_id"] == "7e52264a6dc51b019fc572f221c81e72"
    assert captured["session_id"] == "7e52264a6dc51b019fc572f221c81e72"


def test_dispatch_by_runtime_malformed_id_raises_before_any_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An argument containing no valid conv id (here: truncated) surfaces
    a short ``ClickException`` — and never reaches a store or server
    lookup, where the ``Uuid16`` bind would raise a raw
    ``StatementError`` traceback at the user.
    """

    def _fail_if_called(**kwargs: Any) -> None:
        """Marker — fails the test if any lookup is reached."""
        del kwargs
        raise AssertionError("lookup reached with a malformed conv id")

    monkeypatch.setattr(resume_dispatch, "_read_local_session_labels", _fail_if_called)
    monkeypatch.setattr(resume_dispatch, "_read_wrapper_label_remote", _fail_if_called)

    with pytest.raises(click.ClickException) as excinfo:
        resume_dispatch._dispatch_by_runtime(
            target="7e52264a",
            server=None,
        )

    assert excinfo.value.message == "Invalid session id."


def test_dispatch_by_runtime_legacy_prefixed_id_canonicalized_to_bare_hex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A legacy ``conv_<hex>`` spelling still resolves — and is
    canonicalized to bare hex before lookup and wrapper dispatch, so
    downstream consumers that key sessions on the bare spelling never
    see the prefixed form.
    """
    seen: dict[str, str] = {}

    def _label(*, conv_id: str) -> dict[str, str]:
        """Record the id the store lookup receives."""
        seen["conv_id"] = conv_id
        return {"omnigent.wrapper": "codex-native-ui"}

    monkeypatch.setattr(resume_dispatch, "_read_local_session_labels", _label)
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """Record the kwargs ``run_codex_native`` was called with."""
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.codex_native.main.run_codex_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="conv_415c9954e2fe4b9276083a4d2c66f689",
        server=None,
    )

    assert seen["conv_id"] == "415c9954e2fe4b9276083a4d2c66f689"
    assert captured["session_id"] == "415c9954e2fe4b9276083a4d2c66f689"


def test_dispatch_by_runtime_remote_forwards_non_uuid_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A remote server owns its id space, so a non-uuid id (e.g. a managed
    deployment's numeric node id) must reach the lookup and wrapper
    unchanged. Forcing the local uuid rule on the remote path would
    reject a valid id before the server — the one thing the server is
    there to resolve — ever sees it.
    """
    seen: dict[str, str] = {}

    def _label(*, server: str, conv_id: str) -> str:
        """Record the id the remote lookup receives."""
        seen["conv_id"] = conv_id
        return "claude-code-native-ui"

    monkeypatch.setattr(resume_dispatch, "_read_wrapper_label_remote", _label)
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> None:
        """Record the kwargs ``run_claude_native`` was called with."""
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.run_claude_native", _capture)

    resume_dispatch._dispatch_by_runtime(
        target="2048200000527758",
        server="https://example.com",
    )

    # The raw non-uuid id flows through untouched — not rejected, not reshaped.
    assert seen["conv_id"] == "2048200000527758"
    assert captured["session_id"] == "2048200000527758"


def test_dispatch_by_runtime_non_wrapper_local_raises_with_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Local non-wrapper conv surfaces the ``omnigent run --resume`` hint.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_local_session_labels",
        lambda *, conv_id: {},
    )

    with pytest.raises(click.ClickException) as excinfo:
        resume_dispatch._dispatch_by_runtime(
            target="11dc2163ab84c5afa09348998a2b6690",
            server=None,
        )

    msg = excinfo.value.message
    assert "11dc2163ab84c5afa09348998a2b6690" in msg
    assert "omnigent run --resume" in msg
    assert "<agent.yaml>" in msg


def test_read_local_session_labels_reads_persistent_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Local dispatch classifies sessions from ``~/.omnigent/chat.db``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary persistent Omnigent directory.
    :returns: None.
    """
    import omnigent.chat as chat_mod
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    db_path = tmp_path / "chat.db"
    store = SqlAlchemyConversationStore(f"sqlite:///{db_path}")
    created = store.create_session_with_agent(
        agent_id="12c8c7631b209d1027416b4bf7604999",
        agent_name="codex-native-ui",
        agent_bundle_location="12c8c7631b209d1027416b4bf7604999/bundle",
        agent_description=None,
        labels={"omnigent.wrapper": "codex-native-ui"},
    )
    monkeypatch.setattr(chat_mod, "_omnigent_persistent_dir", lambda: tmp_path)

    result = resume_dispatch._read_local_session_labels(conv_id=created.conversation.id)

    assert result == {"omnigent.wrapper": "codex-native-ui"}


def test_dispatch_by_runtime_non_claude_native_remote_raises_with_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Remote non-claude-native conv ⇒ ``ClickException`` with a
    copy-pasteable ``omnigent run --resume`` hint.

    The hint MUST include both the conv id and the original
    ``--server`` URL so the user's next attempt works without
    them having to remember additional flags. A regression that
    surfaced a generic "wrong runtime" error would leave the
    user stuck.
    """
    monkeypatch.setattr(
        resume_dispatch,
        "_read_wrapper_label_remote",
        lambda *, server, conv_id: None,  # no wrapper label
    )

    def _fail_if_called(**kwargs: Any) -> None:
        """Marker — fails the test if ``run_claude_native`` is called."""
        del kwargs
        raise AssertionError("run_claude_native invoked on non-claude conv")

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.run_claude_native", _fail_if_called)

    with pytest.raises(click.ClickException) as excinfo:
        resume_dispatch._dispatch_by_runtime(
            target="12b8fd5b4413ededb99560e847b32b0e",
            server="https://example.com",
        )
    msg = excinfo.value.message
    # All three load-bearing pieces of the hint must appear.
    assert "12b8fd5b4413ededb99560e847b32b0e" in msg
    assert "omnigent run --resume" in msg
    assert "https://example.com" in msg


# ── _read_wrapper_label_remote ────────────────────────────


def test_read_wrapper_label_remote_returns_label_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Happy path: 200 response with the wrapper label set returns the
    label value, which the caller compares against the claude-native
    sentinel.
    """

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """
        Return a canned ``GET /v1/sessions/{id}`` response.

        :param url: Request URL (used to validate path shape).
        :param headers: Auth headers (ignored).
        :param timeout: Request timeout (ignored).
        :returns: A 200 response with a labelled body.
        """
        del headers, timeout
        assert url.endswith("/v1/sessions/4e92b5a0c0ee6db3f874f9c4a3f855a5"), url
        return httpx.Response(
            200,
            json={
                "id": "4e92b5a0c0ee6db3f874f9c4a3f855a5",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
                "status": "idle",
                "created_at": 1,
                "labels": {"omnigent.wrapper": "claude-code-native-ui"},
            },
        )

    monkeypatch.setattr(httpx, "get", _fake_get)
    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda *, server_url, host_id=None: {},
    )

    result = resume_dispatch._read_wrapper_label_remote(
        server="https://example.com",
        conv_id="4e92b5a0c0ee6db3f874f9c4a3f855a5",
    )
    assert result == "claude-code-native-ui"


def test_read_wrapper_label_remote_returns_none_when_label_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A conv with no ``omnigent.wrapper`` label returns ``None``, which
    the caller treats as "not claude-native" (the right call — wrappers
    stamp their label on every session they own; absence means a
    different runtime).
    """

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Return a 200 with no wrapper label."""
        del url, headers, timeout
        return httpx.Response(
            200,
            json={
                "id": "4e92b5a0c0ee6db3f874f9c4a3f855a5",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
                "status": "idle",
                "created_at": 1,
                "labels": {"some.other": "label"},
            },
        )

    monkeypatch.setattr(httpx, "get", _fake_get)
    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda *, server_url, host_id=None: {},
    )

    result = resume_dispatch._read_wrapper_label_remote(
        server="https://example.com",
        conv_id="4e92b5a0c0ee6db3f874f9c4a3f855a5",
    )
    assert result is None


def test_read_wrapper_label_remote_raises_on_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    404 means the conv id doesn't exist — surface a clear error with
    the conv id and server so the user can fix a typo or check the
    server. Without this, the caller would proceed with a None label
    and surface the generic "not claude-native" hint, which would
    misdirect the user.
    """

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Return a 404."""
        del url, headers, timeout
        return httpx.Response(404, json={"error": {"code": "not_found"}})

    monkeypatch.setattr(httpx, "get", _fake_get)
    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda *, server_url, host_id=None: {},
    )

    with pytest.raises(click.ClickException) as excinfo:
        resume_dispatch._read_wrapper_label_remote(
            server="https://example.com",
            conv_id="5eca720dc2bc6cdc3a99028d7bd0f917",
        )
    assert "5eca720dc2bc6cdc3a99028d7bd0f917" in excinfo.value.message
    assert "not found" in excinfo.value.message


# ── _resolve_current_user_id ──────────────────────────────


def test_resolve_current_user_id_returns_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Happy path: ``GET /v1/me`` answers 200 with a ``user_id`` → return it.

    The cross-agent picker feeds this to its owner filter so ``omnigent
    resume`` lists only the caller's own sessions.
    """

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Return a canned ``GET /v1/me`` identity."""
        del headers, timeout
        assert url.endswith("/v1/me"), url
        return httpx.Response(200, json={"user_id": "alice@example.com", "is_admin": False})

    monkeypatch.setattr(httpx, "get", _fake_get)

    result = resume_dispatch._resolve_current_user_id(
        base_url="https://example.com",
        headers={},
    )
    assert result == "alice@example.com"


def test_resolve_current_user_id_none_when_server_has_no_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A permissionless single-user server answers ``user_id: null`` → ``None``.

    There is no sharing on such a server, so the picker must fall back to
    listing everything (no owner filter) rather than hiding all rows.
    """

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Return the unauthenticated-identity shape."""
        del url, headers, timeout
        return httpx.Response(200, json={"user_id": None, "is_admin": False})

    monkeypatch.setattr(httpx, "get", _fake_get)

    result = resume_dispatch._resolve_current_user_id(
        base_url="https://example.com",
        headers={},
    )
    assert result is None


def test_resolve_current_user_id_none_on_non_200(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A non-200 (e.g. OIDC 401 with a ``login_url``) yields ``None`` — the
    picker lists everything rather than failing. Resume stays usable even
    when identity can't be resolved.
    """

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Return a 401 login-required response."""
        del url, headers, timeout
        return httpx.Response(401, json={"user_id": None, "login_url": "/login"})

    monkeypatch.setattr(httpx, "get", _fake_get)

    result = resume_dispatch._resolve_current_user_id(
        base_url="https://example.com",
        headers={},
    )
    assert result is None


def test_resolve_current_user_id_none_on_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A transport failure must NEVER break resume — it degrades to ``None``
    (no owner filter), same as any other unresolved-identity case.
    """

    def _fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        """Raise the network error the picker must swallow."""
        del url, headers, timeout
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", _fake_get)

    result = resume_dispatch._resolve_current_user_id(
        base_url="https://example.com",
        headers={},
    )
    assert result is None


_LOCAL_SERVER_URL = "http://127.0.0.1:8123"
_ROLE_WRAPPERS = pytest.mark.parametrize(
    ("wrapper", "run_native"),
    [
        ("claude-code-native-ui", "omnigent.harnesses.claude_native.main.run_claude_native"),
        ("codex-native-ui", "omnigent.harnesses.codex_native.main.run_codex_native"),
    ],
)


def _local_role_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    wrapper: str,
    role_label: str,
    daemon_status: int,
) -> tuple[str, list[str | None], list[str]]:
    """
    Store a role session locally and stub the local daemon's server.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary persistent Omnigent directory.
    :param wrapper: The session's wrapper label.
    :param role_label: The label marking a role, or a role's descendant.
    :param daemon_status: Status the daemon's server answers the session lookup with.
    :returns: The session id, the servers ``_ensure_backend`` got, and the URLs fetched.
    """
    import omnigent.chat as chat_mod
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'chat.db'}")
    created = store.create_session_with_agent(
        agent_id="12c8c7631b209d1027416b4bf7604999",
        agent_name=wrapper,
        agent_bundle_location="12c8c7631b209d1027416b4bf7604999/bundle",
        agent_description=None,
        labels={"omnigent.wrapper": wrapper, role_label: "1"},
    )
    monkeypatch.setattr(chat_mod, "_omnigent_persistent_dir", lambda: tmp_path)
    # No stored login is read; the stubbed server below answers without one.
    monkeypatch.setattr(chat_mod, "_remote_headers", lambda **_kwargs: {})
    ensured: list[str | None] = []
    fetched: list[str] = []

    def _ensure(server: str | None) -> str:
        ensured.append(server)
        return _LOCAL_SERVER_URL

    def _get(url: str, **_kwargs: Any) -> httpx.Response:
        fetched.append(url)
        return httpx.Response(
            daemon_status,
            json={"labels": {"omnigent.wrapper": wrapper}},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("omnigent.cli._ensure_backend", _ensure)
    monkeypatch.setattr(resume_dispatch.httpx, "get", _get)
    return created.conversation.id, ensured, fetched


@_ROLE_WRAPPERS
@pytest.mark.parametrize(
    "role_label",
    ["omnigent.project_identity_id", "omnigent.role_approval_required"],
)
def test_dispatch_by_runtime_local_role_session_resumes_through_the_daemon(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wrapper: str,
    run_native: str,
    role_label: str,
) -> None:
    """
    A local role session resumes as ``omnigent <cli> --resume`` does, via the daemon.

    Only the daemon's runner starts a role's terminal from its validated launch args;
    the wrapper's own local server would launch it from the CLI's command line.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary persistent Omnigent directory.
    :param wrapper: The session's wrapper label.
    :param run_native: Dotted path of the wrapper's ``run_native`` entry point.
    :param role_label: The label marking a role, or a role's descendant.
    :returns: None.
    """
    session_id, ensured, fetched = _local_role_session(
        monkeypatch, tmp_path, wrapper=wrapper, role_label=role_label, daemon_status=200
    )
    captured: dict[str, Any] = {}
    monkeypatch.setattr(run_native, lambda **kwargs: captured.update(kwargs))

    resume_dispatch._dispatch_by_runtime(target=session_id, server=None)

    assert ensured == [None]
    # The daemon's own server holds the session the local store found.
    assert fetched == [f"{_LOCAL_SERVER_URL}/v1/sessions/{session_id}"]
    assert captured == {"server": _LOCAL_SERVER_URL, "session_id": session_id, "extra_args": ()}


@_ROLE_WRAPPERS
def test_dispatch_by_runtime_local_role_session_refuses_a_daemon_on_another_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wrapper: str,
    run_native: str,
) -> None:
    """
    A daemon whose server lacks the local session uses another database; say so.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary persistent Omnigent directory.
    :param wrapper: The session's wrapper label.
    :param run_native: Dotted path of the wrapper's ``run_native`` entry point.
    :returns: None.
    """
    session_id, ensured, _fetched = _local_role_session(
        monkeypatch,
        tmp_path,
        wrapper=wrapper,
        role_label="omnigent.project_identity_id",
        daemon_status=404,
    )

    def _fail_if_called(**kwargs: Any) -> None:
        raise AssertionError(f"resumed on a server without the session: {kwargs}")

    monkeypatch.setattr(run_native, _fail_if_called)

    with pytest.raises(click.ClickException) as excinfo:
        resume_dispatch._dispatch_by_runtime(target=session_id, server=None)

    assert ensured == [None]
    assert str(tmp_path / "chat.db") in excinfo.value.message
    assert "OMNIGENT_DATABASE_URI" in excinfo.value.message
