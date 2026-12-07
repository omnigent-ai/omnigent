"""Resume rollouts tests for Codex session."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import click
import httpx
import pytest

from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
from omnigent.harnesses.codex_native import main as codex_native
from omnigent.inner.native_attachments import attachment_cache_dir
from tests.harnesses.codex_native.session._support import (
    _resume_items_page,
    _write_source_rollout,
)


def test_clone_codex_rollout_rewrites_id_and_structural_cwd_into_clone_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Cloning rewrites only the thread id and structural cwd in the clone home.

    Proves the surgical rewrite: ``session_meta.id`` becomes the target
    id, ``session_meta.cwd`` and ``turn_context.cwd`` become the clone
    workspace, the rollout lands in the CLONE's CODEX_HOME under the
    target id, and record order is preserved.
    """
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "bridges"
    )
    source_thread = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    target_thread = "019eaa11-1111-7222-8333-444455556666"
    source_cwd = "/repo/worktree-source"
    clone_cwd = tmp_path / "worktree-clone"

    source_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_source"))
    _write_source_rollout(codex_home=source_home, thread_id=source_thread, source_cwd=source_cwd)
    clone_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_clone"))

    result = codex_native._clone_codex_rollout(
        source_session_id="conv_source",
        source_thread_id=source_thread,
        target_thread_id=target_thread,
        clone_codex_home=clone_home,
        clone_workspace=clone_cwd,
    )

    assert result is not None
    # Lands in the CLONE's home, under the target id, preserving the
    # source's date-partitioned layout.
    assert clone_home in result.parents, f"{result} not under clone home {clone_home}"
    assert source_home not in result.parents
    assert result.name == f"rollout-2026-06-05T15-23-07-{target_thread}.jsonl"

    records = [json.loads(line) for line in result.read_text().splitlines()]
    # Order preserved: session_meta, turn_context, message, function_call_output.
    assert [r["type"] for r in records] == [
        "session_meta",
        "turn_context",
        "response_item",
        "response_item",
    ]
    meta = records[0]["payload"]
    assert meta["id"] == target_thread, "session_meta.id must be rewritten to the target thread id"
    assert meta["cwd"] == str(clone_cwd), (
        "session_meta.cwd must be rewritten to the clone workspace"
    )
    assert records[1]["payload"]["cwd"] == str(clone_cwd), "turn_context.cwd must be rewritten"


def test_clone_codex_rollout_leaves_historical_cwd_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Cloning never rewrites cwd inside message / tool-output bodies.

    The historical ``cwd`` mentions (a developer message and a
    function_call_output) record what actually happened in the source
    workspace; rewriting them would fabricate history. Only the two
    structural fields move.
    """
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "bridges"
    )
    source_thread = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    target_thread = "019eaa11-1111-7222-8333-444455556666"
    source_cwd = "/repo/worktree-source"
    clone_cwd = tmp_path / "worktree-clone"

    source_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_source"))
    source_rollout = _write_source_rollout(
        codex_home=source_home, thread_id=source_thread, source_cwd=source_cwd
    )
    clone_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_clone"))

    result = codex_native._clone_codex_rollout(
        source_session_id="conv_source",
        source_thread_id=source_thread,
        target_thread_id=target_thread,
        clone_codex_home=clone_home,
        clone_workspace=clone_cwd,
    )

    assert result is not None
    records = [json.loads(line) for line in result.read_text().splitlines()]
    developer_text = records[2]["payload"]["content"][0]["text"]
    tool_output = records[3]["payload"]["output"]
    # Both historical bodies still reference the SOURCE cwd verbatim.
    assert source_cwd in developer_text, "historical message body must be preserved"
    assert source_cwd in tool_output, "historical tool output must be preserved"
    assert str(clone_cwd) not in developer_text, "clone cwd must not leak into message history"
    assert str(clone_cwd) not in tool_output, "clone cwd must not leak into tool output"
    # Historical lines (indices 2-3) must be copied byte-for-byte. JSON
    # re-serialization would lose the fixture's spaces and fail this check.
    source_lines = source_rollout.read_text().splitlines()
    clone_lines = result.read_text().splitlines()
    assert clone_lines[2] == source_lines[2], "historical message line must be byte-identical"
    assert clone_lines[3] == source_lines[3], "historical tool-output line must be byte-identical"


def test_clone_codex_rollout_leaves_source_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source rollout is read-only — cloning never mutates it."""
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "bridges"
    )
    source_thread = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    source_cwd = "/repo/worktree-source"

    source_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_source"))
    source_rollout = _write_source_rollout(
        codex_home=source_home, thread_id=source_thread, source_cwd=source_cwd
    )
    before = source_rollout.read_bytes()
    clone_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_clone"))

    codex_native._clone_codex_rollout(
        source_session_id="conv_source",
        source_thread_id=source_thread,
        target_thread_id="019eaa11-1111-7222-8333-444455556666",
        clone_codex_home=clone_home,
        clone_workspace=tmp_path / "clone",
    )

    assert source_rollout.read_bytes() == before, (
        "source rollout must be byte-identical after clone"
    )


def test_clone_codex_rollout_returns_none_when_source_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Cloning returns None when the source rollout isn't on this host.

    The caller treats None as "launch fresh" — a fork to a host without
    the source rollout must not strand the clone pointing at a missing
    thread.
    """
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "bridges"
    )
    clone_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_clone"))

    result = codex_native._clone_codex_rollout(
        source_session_id="conv_missing",
        source_thread_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        target_thread_id="019eaa11-1111-7222-8333-444455556666",
        clone_codex_home=clone_home,
        clone_workspace=tmp_path / "clone",
    )

    assert result is None


def test_clone_codex_rollout_returns_none_for_unsafe_target_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An unsafe target id is rejected before any filesystem write.

    Guards against path traversal via the minted id being interpolated
    into the rollout filename.
    """
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "bridges"
    )
    source_thread = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    source_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_source"))
    _write_source_rollout(codex_home=source_home, thread_id=source_thread, source_cwd="/repo/src")
    clone_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id("conv_clone"))

    result = codex_native._clone_codex_rollout(
        source_session_id="conv_source",
        source_thread_id=source_thread,
        target_thread_id="../../etc/passwd",
        clone_codex_home=clone_home,
        clone_workspace=tmp_path / "clone",
    )

    assert result is None


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_replays_before_history_fetch(
    tmp_path: Path,
) -> None:
    """A successful dead-letter replay is included in the rebuilt snapshot."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    replay_data = {
        "item_type": "message",
        "item_data": {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "recovered reply"}],
        },
        "response_id": "turn_recovered",
        "source_id": "codex:item:recovered",
    }
    codex_native_forwarder.append_dead_letter(
        tmp_path,
        session_id="conv_codex",
        event_type="external_conversation_item",
        payload=replay_data,
        reason="http 503",
        http_status=503,
    )
    request_order: list[str] = []
    server_items: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_order.append(request.method)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body == {"type": "external_conversation_item", "data": replay_data}
            server_items.append(
                {
                    "id": "msg_recovered",
                    "response_id": replay_data["response_id"],
                    "type": "message",
                    **replay_data["item_data"],
                }
            )
            return httpx.Response(200)
        assert request.url.path == "/v1/sessions/conv_codex/items"
        return httpx.Response(200, json={"data": server_items, "has_more": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        rollout = await codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=thread_id,
            codex_home=codex_home,
            workspace=tmp_path.resolve(),
            model_provider="omnigent_databricks",
            codex_path=None,
        )

    records = [json.loads(line) for line in rollout.read_text().splitlines()]
    assert request_order == ["POST", "GET"]
    assert not (tmp_path / "dead_letter.jsonl").exists()
    assert any(
        record["type"] == "response_item" and record["payload"].get("id") == "msg_recovered"
        for record in records
    )


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_restores_a_zip_outside_the_workspace(
    tmp_path: Path,
) -> None:
    """A cold rollout rebuild downloads ZIP files without changing the checkout."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    codex_home = tmp_path / "bridge" / "codex-home"
    zip_bytes = b"PK\x03\x04 resumed zip"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/resources/files/file_zip/content"):
            return httpx.Response(200, content=zip_bytes)
        if path.endswith("/resources/files/file_zip"):
            return httpx.Response(
                200,
                json={"id": "file_zip", "name": "bundle.zip", "content_type": "application/zip"},
            )
        item = {
            "id": "msg_user_1",
            "response_id": "codex_turn_1",
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_file", "file_id": "file_zip", "filename": "bundle.zip"},
                {"type": "input_text", "text": "unpack this"},
            ],
        }
        return httpx.Response(200, json={"data": [item], "has_more": False})

    transport = httpx.MockTransport(handler)
    expected = attachment_cache_dir(codex_home.parent) / "bundle.zip"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for attempt in range(2):
            rollout = await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
                codex_home=codex_home,
                workspace=workspace,
                model_provider="omnigent_databricks",
                codex_path=None,
            )
            assert expected.read_bytes() == zip_bytes
            assert list(workspace.iterdir()) == []
            if attempt == 0:
                expected.unlink()

    assert expected.read_bytes() == zip_bytes
    records = [json.loads(line) for line in rollout.read_text(encoding="utf-8").splitlines()]
    user_item = next(r["payload"] for r in records if r["type"] == "response_item")
    assert user_item["content"] == [
        {"type": "input_text", "text": f"[Attached: {expected}]"},
        {"type": "input_text", "text": "unpack this"},
    ]


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_synthesizes_omnigent_history(
    tmp_path: Path,
) -> None:
    """
    Cross-machine Codex resume rebuilds a local rollout from Omnigent history.

    The server can know the Omnigent conversation and Codex thread id while the
    current host has no ``$CODEX_HOME/sessions/.../rollout-*-<thread>.jsonl``.
    This helper must fetch committed Omnigent items, follow pagination, and write
    the response items before ``codex resume <thread>`` launches. If it only
    checked for local rollout state, this test would leave no file to read.

    :param tmp_path: Temporary directory for isolated ``CODEX_HOME`` and cwd.
    """
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    codex_home = tmp_path / "codex-home"
    requested_urls: list[str] = []
    first_page = [
        {
            "id": "msg_user_1",
            "response_id": "codex_turn_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "open TODO.md"}],
        },
        {
            "id": "fc_shell_1",
            "response_id": "codex_turn_1",
            "type": "function_call",
            "name": "shell",
            "arguments": '{"command":"cat TODO.md"}',
            "call_id": "call_shell_1",
        },
    ]
    second_page = [
        {
            "id": "fco_shell_1",
            "response_id": "codex_turn_1",
            "type": "function_call_output",
            "call_id": "call_shell_1",
            "output": "contents",
        },
        {
            "id": "msg_assistant_1",
            "response_id": "codex_turn_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "TODO.md says contents"}],
        },
        {
            "id": "msg_user_interrupted",
            "response_id": "codex_turn_interrupted",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "apply risky change"}],
        },
        {
            "id": "msg_assistant_interrupted",
            "response_id": "codex_turn_interrupted",
            "type": "message",
            "role": "assistant",
            "interrupted": True,
            "content": [{"type": "output_text", "text": "partially applied"}],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve two chronological item pages.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent response.
        """
        requested_urls.append(str(request.url))
        assert request.url.path == "/v1/sessions/conv_codex/items"
        # Serve two-item cursor pages to split the call from its output.
        return httpx.Response(
            200,
            json=_resume_items_page(
                [*first_page, *second_page], {**dict(request.url.params), "limit": "2"}
            ),
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rollout = await codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=thread_id,
            codex_home=codex_home,
            workspace=workspace.resolve(),
            model_provider="omnigent_databricks",
            codex_path=None,
        )

    assert rollout is not None
    assert codex_home in rollout.parents
    assert rollout.name.endswith(f"-{thread_id}.jsonl")
    records = [
        json.loads(line)
        for line in rollout.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record["type"] for record in records] == [
        "session_meta",
        "turn_context",
        "response_item",
        "event_msg",
        "response_item",
        "response_item",
        "response_item",
        "event_msg",
    ]
    assert records[0]["payload"]["id"] == thread_id
    assert records[0]["payload"]["cwd"] == str(workspace.resolve())
    # codex >= 0.133 refuses to parse a rollout whose session_meta lacks
    # timestamp/cli_version, and its thread-store backfill breaks resume
    # when model_provider is absent (verified against codex 0.136.0).
    assert records[0]["payload"]["timestamp"] == records[0]["timestamp"]
    assert records[0]["payload"]["cli_version"] == "0.0.0"
    assert records[0]["payload"]["model_provider"] == "omnigent_databricks"
    assert records[1]["payload"]["turn_id"] == "turn_1"
    assert records[1]["payload"]["cwd"] == str(workspace.resolve())
    assert records[2]["payload"] == {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "open TODO.md"}],
        "id": "msg_user_1",
    }
    # Visible-turn reconstruction reads event_msg mirrors, not
    # response_item history: without them codex resumes an empty thread.
    assert records[3]["payload"] == {
        "type": "user_message",
        "message": "open TODO.md",
        "images": [],
        "local_images": [],
        "text_elements": [],
    }
    assert records[4]["payload"] == {
        "type": "function_call",
        "name": "shell",
        "arguments": '{"command":"cat TODO.md"}',
        "call_id": "call_shell_1",
        "id": "fc_shell_1",
    }
    assert records[5]["payload"] == {
        "type": "function_call_output",
        "call_id": "call_shell_1",
        "output": "contents",
        "id": "fco_shell_1",
    }
    assert records[6]["payload"] == {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "TODO.md says contents"}],
        "id": "msg_assistant_1",
    }
    assert records[7]["payload"] == {
        "type": "agent_message",
        "message": "TODO.md says contents",
        "phase": "final_answer",
        "memory_citation": None,
    }
    restored_payloads = [
        record["payload"] for record in records if record["type"] == "response_item"
    ]
    assert all(payload.get("id") != "msg_user_interrupted" for payload in restored_payloads)
    assert all(payload.get("id") != "msg_assistant_interrupted" for payload in restored_payloads)
    restored_text = json.dumps(restored_payloads)
    assert "apply risky change" not in restored_text
    assert "partially applied" not in restored_text
    assert any("after=fco_shell_1" in url for url in requested_urls), (
        f"history pagination was not followed; requests were {requested_urls!r}"
    )


def _replayed_function_calls(arguments: str, *, compacted: bool = False) -> list[dict[str, Any]]:
    """Rebuild a rollout holding one call with ``arguments`` and its output."""
    call = {
        "id": "fc_patch",
        "response_id": "codex_turn_1",
        "type": "function_call",
        "name": "apply_patch",
        "namespace": "functions",
        "arguments": arguments,
        "call_id": "call_patch",
    }
    items = [
        call,
        {
            "id": "fco_patch",
            "response_id": "codex_turn_1",
            "type": "function_call_output",
            "call_id": "call_patch",
            "output": "delete /workspace/fixtures/big.json",
        },
    ]
    if compacted:
        items = [{"type": "compaction", "compacted_messages": items}]
    records = codex_native._codex_rollout_records_from_session_items(
        items,
        session_id="conv_codex",
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=Path("/workspace"),
        model_provider="omnigent_databricks",
        cli_version="0.154.0",
    )
    assert call["arguments"] == arguments
    if compacted:
        return records[1]["payload"]["replacement_history"]
    return [
        record["payload"]
        for record in records
        if record["type"] == "response_item"
        and record["payload"]["type"] in ("function_call", "function_call_output")
    ]


@pytest.mark.parametrize("compacted", [False, True])
def test_rollout_records_replay_oversized_function_call_arguments_as_a_stub(
    compacted: bool,
) -> None:
    """
    A call too large for the Responses API replays as a stub, paired with its output.

    The apply_patch mirror carries a deleted file's whole content, so a rebuilt
    thread would resend arguments over the API's 1,048,576-character limit and
    every later request in the session would fail.
    """
    arguments = json.dumps(
        {
            "changes": [
                {
                    "path": "/workspace/fixtures/big.json",
                    "kind": {"type": "delete"},
                    "diff": "x" * 1_200_000,
                }
            ]
        }
    )

    call, output = _replayed_function_calls(arguments, compacted=compacted)

    assert call["name"] == "apply_patch"
    assert call["call_id"] == "call_patch"
    assert call["namespace"] == "functions"
    assert call["id"] == "fc_patch"
    assert json.loads(call["arguments"]) == {
        "omitted": f"{len(arguments)} characters of arguments, too large to replay"
    }
    assert output["type"] == "function_call_output"
    assert output["call_id"] == "call_patch"


@pytest.mark.parametrize("compacted", [False, True])
def test_rollout_records_replay_arguments_at_the_limit_verbatim(compacted: bool) -> None:
    """Arguments exactly at the replay cap are kept as written."""
    prefix = '{"command":"'
    suffix = '"}'
    filler = "a" * (codex_native._MAX_REPLAYED_ARGUMENTS_CHARS - len(prefix) - len(suffix))
    arguments = prefix + filler + suffix
    assert len(arguments) == codex_native._MAX_REPLAYED_ARGUMENTS_CHARS

    call, _output = _replayed_function_calls(arguments, compacted=compacted)

    assert call["arguments"] == arguments


def test_rollout_records_keep_function_call_namespace() -> None:
    """Replay keeps a tool call's namespace; default-namespace calls stay bare."""
    records = codex_native._codex_rollout_records_from_session_items(
        [
            {
                "id": "fc_sleep",
                "response_id": "codex_turn_1",
                "type": "function_call",
                "name": "sleep",
                "namespace": "container",
                "arguments": '{"seconds":2}',
                "call_id": "call_sleep",
            },
            {
                "id": "fco_sleep",
                "response_id": "codex_turn_1",
                "type": "function_call_output",
                "call_id": "call_sleep",
                "output": "slept",
            },
            {
                "id": "fc_shell",
                "response_id": "codex_turn_1",
                "type": "function_call",
                "name": "shell",
                "arguments": '{"command":"ls"}',
                "call_id": "call_shell",
            },
        ],
        session_id="conv_codex",
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=Path("/workspace"),
        model_provider="omnigent_databricks",
        cli_version="0.154.0",
    )

    calls = [
        record["payload"]
        for record in records
        if record["type"] == "response_item" and record["payload"]["type"] == "function_call"
    ]
    assert calls == [
        {
            "type": "function_call",
            "name": "sleep",
            "namespace": "container",
            "arguments": '{"seconds":2}',
            "call_id": "call_sleep",
            "id": "fc_sleep",
        },
        {
            "type": "function_call",
            "name": "shell",
            "arguments": '{"command":"ls"}',
            "call_id": "call_shell",
            "id": "fc_shell",
        },
    ]


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_refreshes_existing_from_server(
    tmp_path: Path,
) -> None:
    """
    Codex cold resume refreshes an existing rollout from server history.

    The server transcript is authoritative on cold resume. A stale local
    rollout must be atomically replaced with the committed Omnigent items
    instead of silently preserving divergent history.

    :param tmp_path: Temporary directory for isolated ``CODEX_HOME``.
    """
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    existing = _write_source_rollout(
        codex_home=codex_home,
        thread_id=thread_id,
        source_cwd="/stale/cwd",
    )
    before = existing.read_bytes()
    workspace = (tmp_path / "workspace").resolve()
    requested = False

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve the authoritative Omnigent history.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent item page.
        """
        nonlocal requested
        requested = True
        assert request.url.path == "/v1/sessions/conv_codex/items"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "msg_server",
                        "response_id": "codex_turn_server",
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "authoritative server history"}
                        ],
                    }
                ],
                "has_more": False,
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rollout = await codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=thread_id,
            codex_home=codex_home,
            workspace=workspace,
            model_provider="omnigent_databricks",
            codex_path=None,
        )

    assert requested
    assert rollout == existing
    assert existing.read_bytes() != before
    records = [json.loads(line) for line in existing.read_text().splitlines()]
    assert records[0]["payload"]["cwd"] == str(workspace)
    assert "authoritative server history" in json.dumps(records)
    assert "/stale/cwd" not in json.dumps(records)


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_empty_server_history_wins(
    tmp_path: Path,
) -> None:
    """A successful empty server history replaces divergent local-only records."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    existing = _write_source_rollout(
        codex_home=codex_home,
        thread_id=thread_id,
        source_cwd="/local/only",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/conv_codex/items"
        return httpx.Response(200, json={"data": [], "has_more": False})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rollout = await codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=thread_id,
            codex_home=codex_home,
            workspace=(tmp_path / "workspace").resolve(),
            model_provider="omnigent_databricks",
            codex_path=None,
        )

    assert rollout == existing
    records = [json.loads(line) for line in existing.read_text().splitlines()]
    assert [record["type"] for record in records] == ["session_meta"]
    assert "/local/only" not in json.dumps(records)


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_uses_unique_atomic_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Separate cold-resume writers never share a temporary rollout path."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    replaced_from: list[Path] = []
    real_replace = os.replace

    def recording_replace(source: os.PathLike[str], target: os.PathLike[str]) -> None:
        replaced_from.append(Path(source))
        real_replace(source, target)

    monkeypatch.setattr(codex_native.os, "replace", recording_replace)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/conv_codex/items"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "msg_server",
                        "response_id": "codex_turn_server",
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "server history"}],
                    }
                ],
                "has_more": False,
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(2):
            await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id=thread_id,
                codex_home=codex_home,
                workspace=(tmp_path / "workspace").resolve(),
                model_provider="omnigent_databricks",
                codex_path=None,
            )

    assert len(replaced_from) == 2
    assert replaced_from[0] != replaced_from[1]
    assert all(path.suffix == ".tmp" for path in replaced_from)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["server", "transport"])
async def test_ensure_local_codex_resume_rollout_falls_back_when_server_unavailable(
    tmp_path: Path,
    failure: str,
) -> None:
    """A transient server failure falls back to a valid local rollout."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    existing = _write_source_rollout(
        codex_home=codex_home,
        thread_id=thread_id,
        source_cwd="/local/fallback",
    )
    before = existing.read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "transport":
            raise httpx.ReadError("connection dropped", request=request)
        return httpx.Response(503, json={"error": {"code": "unavailable"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rollout = await codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=thread_id,
            codex_home=codex_home,
            workspace=(tmp_path / "workspace").resolve(),
            model_provider="omnigent_databricks",
            codex_path=None,
        )

    assert rollout == existing
    assert existing.read_bytes() == before


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_does_not_fallback_on_4xx(
    tmp_path: Path,
) -> None:
    """A server contract rejection cannot revive a local Codex rollout."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    existing = _write_source_rollout(
        codex_home=codex_home,
        thread_id=thread_id,
        source_cwd="/local/fallback",
    )
    before = existing.read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(404, json={"error": {"code": "not_found"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(click.ClickException, match="Failed to fetch history"):
            await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id=thread_id,
                codex_home=codex_home,
                workspace=(tmp_path / "workspace").resolve(),
                model_provider="omnigent_databricks",
                codex_path=None,
            )

    assert existing.read_bytes() == before


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_rejects_invalid_local_fallback(
    tmp_path: Path,
) -> None:
    """An unavailable server cannot fall back to a malformed local rollout."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    invalid = (
        codex_home
        / "sessions"
        / "2026"
        / "09"
        / "11"
        / f"rollout-2026-09-11T00-00-00-{thread_id}.jsonl"
    )
    invalid.parent.mkdir(parents=True)
    invalid.write_text("not json\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(503, json={"error": {"code": "unavailable"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(click.ClickException, match="Failed to fetch history"):
            await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id=thread_id,
                codex_home=codex_home,
                workspace=(tmp_path / "workspace").resolve(),
                model_provider="omnigent_databricks",
                codex_path=None,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_item", [None, "not an object", 42])
async def test_ensure_local_codex_resume_rollout_rejects_non_object_server_item(
    tmp_path: Path,
    bad_item: object,
) -> None:
    """Malformed entries in a successful server page fail closed."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    codex_home = tmp_path / "codex-home"
    existing = _write_source_rollout(
        codex_home=codex_home,
        thread_id=thread_id,
        source_cwd="/local/fallback",
    )
    before = existing.read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"data": [bad_item], "has_more": False})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(click.ClickException, match="non-object item at index 0"):
            await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id=thread_id,
                codex_home=codex_home,
                workspace=(tmp_path / "workspace").resolve(),
                model_provider="omnigent_databricks",
                codex_path=None,
            )

    assert existing.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_item", "message"),
    [
        (
            {
                "id": "fc_bad",
                "response_id": "codex_turn_1",
                "type": "function_call",
                "name": "",
                "call_id": "call_shell_1",
                "arguments": "{}",
            },
            "function_call 'fc_bad' has an invalid name",
        ),
        (
            {
                "id": "fc_bad",
                "response_id": "codex_turn_1",
                "type": "function_call",
                "name": "shell",
                "call_id": "",
                "arguments": "{}",
            },
            "function_call 'fc_bad' has an invalid call_id",
        ),
        (
            {
                "id": "fc_bad",
                "response_id": "codex_turn_1",
                "type": "function_call",
                "name": "shell",
                "call_id": "call_shell_1",
            },
            "function_call 'fc_bad' has non-string arguments",
        ),
        (
            {
                "id": "fco_bad",
                "response_id": "codex_turn_1",
                "type": "function_call_output",
                "call_id": "",
                "output": "done",
            },
            "function_call_output 'fco_bad' has an invalid call_id",
        ),
        (
            {
                "id": "fco_bad",
                "response_id": "codex_turn_1",
                "type": "function_call_output",
                "call_id": "call_shell_1",
            },
            "function_call_output 'fco_bad' has non-string output",
        ),
    ],
)
async def test_ensure_local_codex_resume_rollout_rejects_malformed_tool_history(
    tmp_path: Path,
    bad_item: dict[str, Any],
    message: str,
) -> None:
    """
    Codex rollout synthesis fails loudly for corrupt Omnigent tool history.

    Tool call ``arguments`` and tool ``output`` are required Omnigent string
    fields. Missing values must not be invented as ``{}`` or ``""``,
    because Codex would then resume a tool history that never happened.

    :param tmp_path: Temporary directory for isolated ``CODEX_HOME``.
    :param bad_item: Malformed Omnigent item to serve.
    :param message: Expected diagnostic substring.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Serve malformed Omnigent history.

        :param request: Incoming mock HTTP request.
        :returns: Mock Omnigent item page.
        """
        assert request.url.path == "/v1/sessions/conv_codex/items"
        return httpx.Response(200, json={"data": [bad_item], "has_more": False})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(click.ClickException, match=message):
            await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
                codex_home=tmp_path / "codex-home",
                workspace=(tmp_path / "workspace").resolve(),
                model_provider="omnigent_databricks",
                codex_path=None,
            )


@pytest.mark.asyncio
async def test_ensure_local_codex_resume_rollout_rejects_unsafe_thread_id(
    tmp_path: Path,
) -> None:
    """
    Codex cold resume fails loudly for an unsafe persisted thread id.

    The caller relies on this helper to make ``codex resume <thread>`` viable.
    Returning ``None`` would silently launch Codex without the guaranteed
    rollout this path is responsible for preparing.

    :param tmp_path: Temporary directory for isolated ``CODEX_HOME``.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail if Omnigent history is fetched for an unsafe thread id.

        :param request: Incoming mock HTTP request.
        :returns: Never returns.
        """
        del request
        raise AssertionError("unsafe thread id should be rejected before Omnigent fetch")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(click.ClickException, match="not a safe Codex rollout id"):
            await codex_native._ensure_local_codex_resume_rollout(
                client,
                session_id="conv_codex",
                external_session_id="../../etc/passwd",
                codex_home=tmp_path / "codex-home",
                workspace=(tmp_path / "workspace").resolve(),
                model_provider="omnigent_databricks",
                codex_path=None,
            )


def test_mint_codex_thread_id_is_uuidv7() -> None:
    """
    Minted thread ids are valid UUIDv7 strings.

    Codex thread ids are UUIDv7; the clone resumes via
    ``codex resume <minted_id>``, so the format must match what Codex
    accepts (verified end-to-end by the opt-in fork e2e).
    """
    import uuid as _uuid

    minted = codex_native._mint_codex_thread_id()
    parsed = _uuid.UUID(minted)
    assert parsed.version == 7
    assert codex_native._CODEX_THREAD_ID_RE.fullmatch(minted)


@pytest.mark.parametrize(
    "separator_type",
    [
        None,
        "resource_event",
        "error",
        "routing_decision",
        "slash_command",
        "terminal_command",
        "interrupted_user",
        "interrupted_assistant",
        "interrupted_call",
        "interrupted_output",
    ],
)
def test_rollout_records_replay_parallel_tool_outputs_in_call_order(
    separator_type: str | None,
) -> None:
    """Omitted metadata and interrupted turns cannot split a replayed output run."""

    def call(call_id: str) -> dict[str, Any]:
        return {
            "id": f"fc_{call_id}",
            "response_id": "codex_turn_1",
            "type": "function_call",
            "name": "exec_command",
            "arguments": f'{{"cmd":"run {call_id}"}}',
            "call_id": call_id,
        }

    def output(call_id: str) -> dict[str, Any]:
        return {
            "id": f"fco_{call_id}",
            "response_id": "codex_turn_1",
            "type": "function_call_output",
            "call_id": call_id,
            "output": f"{call_id} done",
        }

    separators: list[dict[str, Any]] = []
    interrupted = separator_type is not None and separator_type.startswith("interrupted_")
    if interrupted:
        if separator_type == "interrupted_call":
            separator = call("call_cancelled")
        elif separator_type == "interrupted_output":
            separator = output("call_cancelled")
        else:
            role = "user" if separator_type == "interrupted_user" else "assistant"
            separator = {
                "type": "message",
                "role": role,
                "content": [
                    {
                        "type": f"{'input' if role == 'user' else 'output'}_text",
                        "text": "cancelled",
                    }
                ],
            }
        separators.append({**separator, "response_id": "codex_cancelled"})
    elif separator_type is not None:
        separators.append({"type": separator_type})
    items = [
        call("call_a"),
        call("call_b"),
        output("call_b"),
        *separators,
        output("call_orphan"),
        output("call_a"),
        {
            "id": "msg_1",
            "response_id": "codex_turn_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "both finished"}],
        },
    ]
    if interrupted:
        items.append(
            {
                "type": "message",
                "response_id": "codex_cancelled",
                "role": "assistant",
                "interrupted": True,
                "content": [{"type": "output_text", "text": "cancelled"}],
            }
        )
    ordered = codex_native._codex_items_with_outputs_in_call_order(items)
    if separator_type is not None and not interrupted:
        assert ordered[3] is items[3]
    assert items[2]["call_id"] == "call_b"
    records = codex_native._codex_rollout_records_from_session_items(
        items,
        session_id="conv_codex",
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=Path("/workspace"),
        model_provider="omnigent_databricks",
        cli_version="0.154.0",
    )

    replayed = [
        (record["payload"]["type"], record["payload"].get("call_id"))
        for record in records
        if record["type"] == "response_item"
    ]
    assert replayed == [
        ("function_call", "call_a"),
        ("function_call", "call_b"),
        ("function_call_output", "call_a"),
        ("function_call_output", "call_b"),
        ("message", None),
    ]


@pytest.mark.parametrize(
    "boundary",
    [
        {"type": "message", "role": "user", "content": [{"type": "input_image"}]},
        {"type": "message", "role": "developer", "content": "instructions"},
        {"type": "reasoning", "summary": []},
        {"type": "native_tool", "name": "view_image"},
        {"type": "compaction", "summary": "compacted"},
        {"type": "unknown_future_item"},
    ],
    ids=["image", "developer", "reasoning", "native_tool", "compaction", "unknown"],
)
def test_replay_output_order_preserves_content_boundaries(boundary: dict[str, Any]) -> None:
    """Output ordering never moves results across content or a compaction snapshot."""
    items = [
        {"type": "function_call", "call_id": "call_a"},
        {"type": "function_call", "call_id": "call_b"},
        {"type": "function_call_output", "call_id": "call_b"},
        boundary,
        {"type": "function_call_output", "call_id": "call_a"},
    ]

    assert codex_native._codex_items_with_outputs_in_call_order(items) == items


def _assert_tool_outputs_follow_their_calls(records: list[dict[str, Any]]) -> None:
    """Assert every replayed function output is preceded by its call in the rollout."""
    seen_call_ids: set[str] = set()
    for record in records:
        if record["type"] == "compacted":
            seen_call_ids = set()
            history = record["payload"]["replacement_history"]
        elif record["type"] == "response_item":
            history = [record["payload"]]
        else:
            continue
        for payload in history:
            if not isinstance(payload, dict):
                continue
            if payload.get("type") == "function_call":
                seen_call_ids.add(payload["call_id"])
            elif payload.get("type") == "function_call_output":
                assert payload["call_id"] in seen_call_ids, payload


def _tool_call(call_id: str, response_id: str = "codex_turn_1") -> dict[str, Any]:
    return {
        "type": "function_call",
        "name": "exec_command",
        "arguments": f'{{"cmd":"run {call_id}"}}',
        "call_id": call_id,
        "response_id": response_id,
    }


def _tool_output(call_id: str, response_id: str = "codex_turn_1") -> dict[str, Any]:
    return {
        "type": "function_call_output",
        "call_id": call_id,
        "output": f"{call_id} done",
        "response_id": response_id,
    }


def _user_message(text: str, response_id: str = "codex_turn_1") -> dict[str, Any]:
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
        "response_id": response_id,
    }


def _assistant_message(text: str, response_id: str = "codex_turn_1") -> dict[str, Any]:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
        "response_id": response_id,
    }


@pytest.mark.parametrize(
    "history",
    [
        pytest.param(
            [
                _user_message("first"),
                _tool_call("call_cancelled", "codex_cancelled"),
                {
                    "type": "message",
                    "role": "assistant",
                    "response_id": "codex_cancelled",
                    "interrupted": True,
                    "content": [{"type": "output_text", "text": "cancelled"}],
                },
                _tool_output("call_cancelled", "codex_turn_2"),
                _user_message("next", "codex_turn_2"),
            ],
            id="output-of-call-dropped-as-interrupted",
        ),
        pytest.param(
            [
                _user_message("first"),
                _tool_output("call_late"),
                _tool_call("call_late"),
                _user_message("next", "codex_turn_2"),
            ],
            id="output-replayed-before-its-call",
        ),
        pytest.param(
            [
                _user_message("first"),
                {
                    "type": "compaction",
                    "summary": "compacted",
                    "compacted_messages": [
                        _user_message("summary"),
                        _tool_output("call_summarized_away"),
                    ],
                    "response_id": "codex_turn_2",
                },
                _user_message("next", "codex_turn_2"),
            ],
            id="compaction-snapshot-output-without-call",
        ),
        pytest.param(
            [
                _user_message("first"),
                _tool_call("call_open"),
                {
                    "type": "compaction",
                    "summary": "compacted",
                    "compacted_messages": [_user_message("summary")],
                    "response_id": "codex_turn_2",
                },
                _tool_output("call_open", "codex_turn_2"),
            ],
            id="output-after-compaction-of-open-call",
        ),
    ],
)
def test_rollout_records_never_replay_tool_output_without_preceding_call(
    history: list[dict[str, Any]],
) -> None:
    """A replayed tool output always follows its call, or is dropped."""
    records = codex_native._codex_rollout_records_from_session_items(
        history,
        session_id="conv_codex",
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=Path("/workspace"),
        model_provider="omnigent_databricks",
        cli_version="0.154.0",
    )

    _assert_tool_outputs_follow_their_calls(records)


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        pytest.param(
            [
                _tool_call("call_long"),
                _assistant_message("still running"),
                _tool_call("call_poll"),
                _tool_output("call_poll"),
                _tool_output("call_long"),
                _assistant_message("finished"),
            ],
            [
                ("function_call", "call_long"),
                ("function_call_output", "call_long"),
                ("message", None),
                ("function_call", "call_poll"),
                ("function_call_output", "call_poll"),
                ("message", None),
            ],
            id="output-stored-after-later-tool-exchange",
        ),
        pytest.param(
            [
                _tool_call("call_long"),
                _tool_call("call_poll"),
                _tool_output("call_poll"),
                _tool_call("call_check"),
                _tool_output("call_long"),
                _tool_output("call_check"),
            ],
            [
                ("function_call", "call_long"),
                ("function_call", "call_poll"),
                ("function_call_output", "call_long"),
                ("function_call_output", "call_poll"),
                ("function_call", "call_check"),
                ("function_call_output", "call_check"),
            ],
            id="output-stored-after-next-tool-call",
        ),
        pytest.param(
            [
                _tool_call("call_a"),
                _tool_call("call_b"),
                _tool_output("call_b"),
                {"type": "resource_event"},
                _assistant_message("b finished"),
                _tool_output("call_a"),
            ],
            [
                ("function_call", "call_a"),
                ("function_call", "call_b"),
                ("function_call_output", "call_a"),
                ("function_call_output", "call_b"),
                ("message", None),
            ],
            id="parallel-output-stored-after-message",
        ),
        pytest.param(
            [
                _tool_call("call_long"),
                _user_message("next", "codex_turn_2"),
                _tool_output("call_long", "codex_turn_2"),
            ],
            [
                ("function_call", "call_long"),
                ("function_call_output", "call_long"),
                ("message", None),
            ],
            id="output-stored-in-later-turn",
        ),
    ],
)
def test_rollout_records_replay_displaced_tool_output_next_to_its_call(
    history: list[dict[str, Any]],
    expected: list[tuple[str, str | None]],
) -> None:
    """A tool output stored after later content replays right after its call."""
    records = codex_native._codex_rollout_records_from_session_items(
        history,
        session_id="conv_codex",
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=Path("/workspace"),
        model_provider="omnigent_databricks",
        cli_version="0.154.0",
    )

    replayed = [
        (record["payload"]["type"], record["payload"].get("call_id"))
        for record in records
        if record["type"] == "response_item"
    ]
    assert replayed == expected


@pytest.mark.parametrize("compactions", [1, 2])
def test_rollout_records_replay_open_call_output_before_post_compaction_messages(
    compactions: int,
) -> None:
    """A call carried into a snapshot keeps its late output ahead of later messages."""
    history: list[dict[str, Any]] = [
        _tool_call("call_long"),
        _assistant_message("still running"),
    ]
    for turn in range(2, compactions + 2):
        response_id = f"codex_turn_{turn}"
        history.extend(
            [
                {
                    "type": "compaction",
                    "summary": "compacted",
                    "compacted_messages": [_user_message("summary", response_id)],
                    "response_id": response_id,
                },
                _user_message("update?", response_id),
            ]
        )
    history.append(_tool_output("call_long", f"codex_turn_{compactions + 1}"))
    records = codex_native._codex_rollout_records_from_session_items(
        history,
        session_id="conv_codex",
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=Path("/workspace"),
        model_provider="test_provider",
        cli_version="0.158.0",
    )

    compacted = next(record for record in records if record["type"] == "compacted")
    replayed = [
        *compacted["payload"]["replacement_history"],
        *(record["payload"] for record in records if record["type"] == "response_item"),
    ]
    assert [(payload["type"], payload.get("call_id")) for payload in replayed] == [
        ("message", None),
        ("function_call", "call_long"),
        ("function_call_output", "call_long"),
        ("message", None),
    ]


def _tail_item(index: int) -> dict[str, Any]:
    """One filler item with a stable id, for history-paging scenarios."""
    response_id = f"codex_turn_{index // 4}"
    if index % 4 == 3:
        return {
            "id": f"item_{index}",
            "response_id": response_id,
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": f"reply {index}"}],
        }
    return {
        "id": f"item_{index}",
        "response_id": response_id,
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": f"prompt {index}"}],
    }


def _tail_compaction(index: int, *, snapshot: object = None) -> dict[str, Any]:
    """One compaction item, optionally without its replacement snapshot."""
    item: dict[str, Any] = {
        "id": f"item_{index}",
        "response_id": f"codex_turn_{index // 4}",
        "type": "compaction",
        "summary": "compacted",
    }
    if snapshot is not None:
        item["compacted_messages"] = snapshot
    return item


def _pin_rollout_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the synthesized-record timestamp so two builds compare exactly."""
    monkeypatch.setattr(
        codex_native, "_codex_rollout_timestamp", lambda: "2026-12-07T00:00:00.000Z"
    )


def _rollout_records(
    items: list[dict[str, Any]], *, cwd: Path = Path("/workspace")
) -> list[dict[str, Any]]:
    """Build rollout records for the resume seam's item set."""
    return codex_native._codex_rollout_records_from_session_items(
        items,
        session_id="conv_codex",
        external_session_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        cwd=cwd,
        model_provider="test_provider",
        cli_version="0.0.0",
    )


async def _tail_items_via_http(
    items: list[dict[str, Any]],
    *,
    stop_after_latest_compaction: bool,
    page_limit: int | None = None,
    replayed_payloads: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str | int | None]]]:
    """Fetch *items* through the resume fetcher against a fake items endpoint."""
    requests: list[dict[str, str | int | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params: dict[str, str | int | None] = {
            key: request.url.params.get(key) for key in ("order", "limit", "after")
        }
        params["url"] = str(request.url)
        requests.append(params)
        served = dict(request.url.params)
        if page_limit is not None:
            served["limit"] = str(page_limit)
        return httpx.Response(200, json=_resume_items_page(items, served))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        fetched = await codex_native._fetch_all_session_items_for_codex_resume(
            client,
            "conv_codex",
            stop_after_latest_compaction=stop_after_latest_compaction,
            replayed_payloads=replayed_payloads,
        )
    return fetched, requests


@pytest.mark.asyncio
async def test_tail_fetch_reads_the_whole_history_without_a_compaction() -> None:
    """An uncompacted history still reads every item, newest page first."""
    items = [_tail_item(i) for i in range(2500)]
    fetched, requests = await _tail_items_via_http(items, stop_after_latest_compaction=True)
    assert len(requests) == 3
    assert [r["order"] for r in requests] == ["desc"] * 3
    assert fetched == items


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("compaction",),
    [
        pytest.param({"type": "compaction", "compacted_messages": []}, id="empty-snapshot"),
        pytest.param({"type": "compaction"}, id="missing-snapshot"),
    ],
)
async def test_tail_fetch_skips_compactions_without_a_snapshot(compaction: dict) -> None:
    """A compaction without a replacement snapshot does not bound the read."""
    items = [_tail_item(i) for i in range(2500)]
    items[2450] = {**_tail_compaction(2450), **compaction}
    items[1200] = _tail_compaction(1200, snapshot=[_user_message("summary")])
    fetched, requests = await _tail_items_via_http(items, stop_after_latest_compaction=True)
    # The snapshot-less compaction at 2450 must not stop the first page; the
    # fetch continues to the page holding the real boundary at 1200.
    assert len(requests) == 2
    assert [item["id"] for item in fetched] == [f"item_{i}" for i in range(500, 2500)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("compaction_index", "expected_pages"),
    [
        pytest.param(2499, 1, id="compaction-is-newest-item"),
        pytest.param(2450, 1, id="compaction-inside-newest-page"),
        pytest.param(1500, 1, id="compaction-on-newest-page-edge"),
        pytest.param(1499, 2, id="compaction-just-below-newest-page"),
    ],
)
async def test_tail_fetch_stops_at_either_side_of_a_page_boundary(
    compaction_index: int, expected_pages: int
) -> None:
    """The stop lands on the page that contains the compaction, boundary or not."""
    items = [_tail_item(i) for i in range(2500)]
    items[compaction_index] = _tail_compaction(
        compaction_index, snapshot=[_user_message("summary")]
    )
    fetched, requests = await _tail_items_via_http(items, stop_after_latest_compaction=True)
    window_start = 1500 - 1000 * (expected_pages - 1)
    assert len(requests) == expected_pages
    assert [(r["order"], r["limit"], r["after"] is None) for r in requests] == [
        ("desc", "1000", True)
    ] + [("desc", "1000", False)] * (expected_pages - 1)
    assert [item["id"] for item in fetched] == [f"item_{i}" for i in range(window_start, 2500)]


@pytest.mark.asyncio
async def test_tail_fetch_keeps_a_snapshot_straddling_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tail window rebuilds the same rollout as the full history."""
    _pin_rollout_timestamp(monkeypatch)
    items: list[dict[str, Any]] = [_tail_item(i) for i in range(2500)]
    items[1600] = {**_tool_call("call_straddle", "codex_turn_400"), "id": "item_1600"}
    items[2450] = _tail_compaction(2450, snapshot=[_user_message("summary")])
    items[2470] = {**_tool_output("call_straddle", "codex_turn_617"), "id": "item_2470"}
    fetched, _ = await _tail_items_via_http(items, stop_after_latest_compaction=True)

    assert _rollout_records(fetched) == _rollout_records(items)
    compacted = next(
        record for record in _rollout_records(fetched) if record["type"] == "compacted"
    )
    # The call opened before the snapshot is carried into it, so its late
    # output still pairs — the same rescue the full history provides.
    assert any(
        payload.get("call_id") == "call_straddle"
        for payload in compacted["payload"]["replacement_history"]
    )


@pytest.mark.asyncio
async def test_tail_fetch_pages_back_to_a_call_on_an_older_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An output's call one page below the snapshot page is still fetched.

    A snapshot-straddling tool call can sit on an older page than the
    compaction. The fetch must keep paging until the output's call is in the
    window, or synthesis drops the output as an orphan.
    """
    _pin_rollout_timestamp(monkeypatch)
    # 250-item pages: page 1 holds 599..350, page 2 holds 349..100.
    items: list[dict[str, Any]] = [_tail_item(i) for i in range(600)]
    items[350] = _tail_compaction(350, snapshot=[_user_message("summary")])
    items[349] = {**_tool_call("call_older_page", "codex_turn_87"), "id": "item_349"}
    items[500] = {**_tool_output("call_older_page", "codex_turn_125"), "id": "item_500"}
    fetched, requests = await _tail_items_via_http(
        items, stop_after_latest_compaction=True, page_limit=250
    )

    # The newest page holds the snapshot but not the call for the output at
    # 500, so the fetch reads one more page before stopping.
    assert len(requests) == 2
    assert [item["id"] for item in fetched] == [f"item_{i}" for i in range(100, 600)]
    assert _rollout_records(fetched) == _rollout_records(items)
    compacted = next(
        record for record in _rollout_records(fetched) if record["type"] == "compacted"
    )
    assert any(
        payload.get("call_id") == "call_older_page"
        for payload in compacted["payload"]["replacement_history"]
    )


@pytest.mark.asyncio
async def test_tail_fetch_pages_back_to_a_call_only_in_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-snapshot output's call must be fetched even if the snapshot has it.

    Synthesis orders a later output against the original call item — pairing
    it and moving it back to its call's exchange — and a call that exists
    only inside the compaction snapshot cannot provide that ordering.
    """
    _pin_rollout_timestamp(monkeypatch)
    # 250-item pages: page 1 holds 599..350, page 2 holds 349..100.
    snapshot_call = {
        "type": "function_call",
        "name": "shell",
        "arguments": "{}",
        "call_id": "call_snap",
        "response_id": "codex_turn_87",
    }
    items: list[dict[str, Any]] = [_tail_item(i) for i in range(600)]
    items[350] = _tail_compaction(350, snapshot=[snapshot_call])
    # The original call sits immediately below the newest page.
    items[349] = {**_tool_call("call_snap", "codex_turn_87"), "id": "item_349"}
    items[400] = {**_user_message("after the snapshot", "codex_turn_100"), "id": "item_400"}
    items[450] = {**_tool_output("call_snap", "codex_turn_112"), "id": "item_450"}
    fetched, requests = await _tail_items_via_http(
        items, stop_after_latest_compaction=True, page_limit=250
    )

    # The newest page holds the snapshot with the call copied inside it, but
    # the original call item is still required for output ordering.
    assert len(requests) == 2
    assert [item["id"] for item in fetched] == [f"item_{i}" for i in range(100, 600)]
    assert _rollout_records(fetched) == _rollout_records(items)


@pytest.mark.asyncio
async def test_tail_fetch_pages_back_to_parallel_calls_below_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parallel outputs are ordered by their original call items.

    Synthesis sorts parallel outputs into call order from the original call
    items; with only the snapshot's copies it keeps stored order, which a
    full-history build would not produce.
    """
    _pin_rollout_timestamp(monkeypatch)
    # 250-item pages: page 1 holds 599..350, page 2 holds 349..100.
    snapshot_calls = [
        {
            "type": "function_call",
            "name": "shell",
            "arguments": "{}",
            "call_id": f"call_{name}",
            "response_id": "codex_turn_87",
        }
        for name in ("a", "b")
    ]
    items: list[dict[str, Any]] = [_tail_item(i) for i in range(600)]
    items[350] = _tail_compaction(350, snapshot=snapshot_calls)
    # Both original calls sit immediately below the newest page.
    items[349] = {**_tool_call("call_b", "codex_turn_87"), "id": "item_349"}
    items[348] = {**_tool_call("call_a", "codex_turn_87"), "id": "item_348"}
    # Outputs stored in the reverse of call order.
    items[400] = {**_tool_output("call_b", "codex_turn_100"), "id": "item_400"}
    items[401] = {**_tool_output("call_a", "codex_turn_100"), "id": "item_401"}
    fetched, requests = await _tail_items_via_http(
        items, stop_after_latest_compaction=True, page_limit=250
    )

    assert len(requests) == 2
    assert [item["id"] for item in fetched] == [f"item_{i}" for i in range(100, 600)]
    assert _rollout_records(fetched) == _rollout_records(items)


@pytest.mark.asyncio
async def test_tail_fetch_pages_back_to_a_replayed_marker_below_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead-letter member of an interrupted group must not be restored.

    A failed item post is replayed at the conversation's end, so its
    interruption marker sits on an older page. Without the replay linkage
    the tail fetch would stop before that marker and restore content the
    full-history build excludes as cancelled.
    """
    _pin_rollout_timestamp(monkeypatch)
    group = "codex_turn_cancelled"
    items: list[dict[str, Any]] = [
        # Index 0: the interrupted group's marker, one page below the window.
        {
            "id": "item_0",
            "response_id": group,
            "type": "message",
            "role": "assistant",
            "interrupted": True,
            "content": [{"type": "output_text", "text": "cancelled mid-turn"}],
        },
        # Index 1: a usable snapshot from another response group.
        {
            "id": "item_1",
            "response_id": "codex_turn_snap",
            "type": "compaction",
            "summary": "compacted",
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "snapshot context"}],
                }
            ],
        },
        # Index 2: the group's late member, replayed to the end of history.
        {
            "id": "item_2",
            "response_id": group,
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "late cancelled partial"}],
        },
    ]
    items.extend(_tail_item(i) for i in range(3, 1001))
    replayed_payloads = [
        {
            "response_id": group,
            "item_type": "message",
            "item_data": {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "late cancelled partial"}],
            },
        }
    ]
    fetched, requests = await _tail_items_via_http(
        items,
        stop_after_latest_compaction=True,
        replayed_payloads=replayed_payloads,
    )

    # The newest 1000-item page holds the snapshot and the replayed member but
    # not the marker, so the fetch reads one more page before stopping.
    assert len(requests) == 2
    assert len(fetched) == 1001
    assert _rollout_records(fetched) == _rollout_records(items)
    rebuilt_text = json.dumps(_rollout_records(fetched))
    assert "late cancelled partial" not in rebuilt_text, (
        "the interrupted group's replayed member must stay excluded"
    )


@pytest.mark.asyncio
async def test_tail_fetch_keeps_a_replayed_member_of_a_completed_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replayed member of a group that was never cancelled stays restored.

    The fetch pages back only far enough to establish the group's
    interruption state — its original run shows no marker — and then keeps
    the late member, matching the full-history build.
    """
    _pin_rollout_timestamp(monkeypatch)
    group = "codex_turn_completed"
    items: list[dict[str, Any]] = [
        # Index 0: the group's original turn, not interrupted.
        {
            "id": "item_0",
            "response_id": group,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "original group turn"}],
        },
        # Index 1: a usable snapshot from another response group.
        {
            "id": "item_1",
            "response_id": "codex_turn_snap",
            "type": "compaction",
            "summary": "compacted",
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "snapshot context"}],
                }
            ],
        },
        # Index 2: the group's late member, replayed to the end of history.
        {
            "id": "item_2",
            "response_id": group,
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "late completed partial"}],
        },
    ]
    items.extend(_tail_item(i) for i in range(3, 1001))
    replayed_payloads = [
        {
            "response_id": group,
            "item_type": "message",
            "item_data": {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "late completed partial"}],
            },
        }
    ]
    fetched, requests = await _tail_items_via_http(
        items,
        stop_after_latest_compaction=True,
        replayed_payloads=replayed_payloads,
    )

    assert len(requests) == 2
    assert len(fetched) == 1001
    assert _rollout_records(fetched) == _rollout_records(items)
    rebuilt_text = json.dumps(_rollout_records(fetched))
    assert "late completed partial" in rebuilt_text, (
        "the completed group's replayed member must stay restored"
    )


@pytest.mark.asyncio
async def test_tail_fetch_skips_a_snapshot_of_an_interrupted_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A snapshot the builder drops as interrupted must not bound the read.

    Rollout synthesis excludes items of interrupted response groups before
    it processes compactions, so a snapshot sharing an interrupted turn's
    response id never becomes the baseline. The fetch must continue to the
    older snapshot the builder would actually apply.
    """
    _pin_rollout_timestamp(monkeypatch)
    items: list[dict[str, Any]] = [_tail_item(i) for i in range(2500)]
    # Turn 612 spans items 2448..2451; an interrupted marker at 2451 makes the
    # builder drop the whole group, including the snapshot at 2450.
    items[2450] = _tail_compaction(2450, snapshot=[_user_message("interrupted summary")])
    items[2451] = {
        "id": "item_2451",
        "response_id": "codex_turn_612",
        "type": "message",
        "role": "assistant",
        "interrupted": True,
        "content": [{"type": "output_text", "text": "cancelled mid-turn"}],
    }
    items[1200] = _tail_compaction(1200, snapshot=[_user_message("summary")])
    fetched, requests = await _tail_items_via_http(items, stop_after_latest_compaction=True)

    # Page 1 (2499..1500) holds only the interrupted group's snapshot, so the
    # fetch continues to the page holding the usable boundary at 1200.
    assert len(requests) == 2
    assert [item["id"] for item in fetched] == [f"item_{i}" for i in range(500, 2500)]
    assert _rollout_records(fetched) == _rollout_records(items)


@pytest.mark.asyncio
async def test_cold_resume_rebuild_stops_fetching_at_the_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold resume of a long compacted history pages only the tail."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    items: list[dict[str, Any]] = [_tail_item(i) for i in range(2500)]
    items[2450] = _tail_compaction(2450, snapshot=[_user_message("summary")])
    requests: list[str] = []
    _pin_rollout_timestamp(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/conv_codex/items"
        requests.append(str(request.url))
        return httpx.Response(200, json=_resume_items_page(items, dict(request.url.params)))

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rollout = await codex_native._ensure_local_codex_resume_rollout(
            client,
            session_id="conv_codex",
            external_session_id=thread_id,
            codex_home=tmp_path / "codex-home",
            workspace=tmp_path.resolve(),
            model_provider="test_provider",
            codex_path=None,
        )

    # One 1000-item newest page covers the whole post-compaction history.
    assert requests == ["http://test/v1/sessions/conv_codex/items?limit=1000&order=desc"]
    records = [json.loads(line) for line in rollout.read_text().splitlines() if line.strip()]
    assert records == _rollout_records(items, cwd=tmp_path.resolve())
