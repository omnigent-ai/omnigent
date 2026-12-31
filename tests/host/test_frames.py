"""Tests for host tunnel frame encode/decode."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable

import pytest

from omnigent.harness_availability import HarnessAvailability
from omnigent.host.frames import (
    HARNESS_NOT_CONFIGURED_ERROR_CODE,
    LAUNCH_HANDLER_FAILED_ERROR_CODE,
    SERVER_CAP_TMUX_READINESS,
    WORKSPACE_MISSING_ERROR_CODE,
    HostCloneRepositoryFrame,
    HostCloneRepositoryResultFrame,
    HostConnectionErrorFrame,
    HostCreateDirFrame,
    HostCreateDirResultFrame,
    HostCreateWorktreeFrame,
    HostCreateWorktreeResultFrame,
    HostDetectCredentialsFrame,
    HostDetectCredentialsResultFrame,
    HostDiskStatusFrame,
    HostDiskVolume,
    HostFsRequestFrame,
    HostFsResultFrame,
    HostFsWriteFrame,
    HostHarnessLoginCancelFrame,
    HostHarnessLoginCancelResultFrame,
    HostHarnessLoginCompletedFrame,
    HostHarnessLoginFrame,
    HostHarnessLoginResultFrame,
    HostHarnessLogoutFrame,
    HostHarnessLogoutResultFrame,
    HostHarnessReadinessFrame,
    HostHelloFrame,
    HostImportedLocalSession,
    HostImportLocalByIdFrame,
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    HostImportLocalSessionChunkFrame,
    HostImportLocalSessionFrame,
    HostInstallHarnessFrame,
    HostInstallHarnessResultFrame,
    HostLaunchRunnerFrame,
    HostLaunchRunnerResultFrame,
    HostListDirEntry,
    HostListDirFrame,
    HostListDirResultFrame,
    HostListWorktreesFrame,
    HostListWorktreesResultFrame,
    HostMcpServersFrame,
    HostMcpServersResultFrame,
    HostMcpToolsFrame,
    HostMcpToolsResultFrame,
    HostModelOptionsFrame,
    HostModelOptionsResultFrame,
    HostPluginsFrame,
    HostPluginsResultFrame,
    HostProbeAccountsFrame,
    HostProbeAccountsResultFrame,
    HostRecoverSessionsFrame,
    HostRefreshHarnessesFrame,
    HostRefreshHarnessesResultFrame,
    HostRemoveWorktreeFrame,
    HostRemoveWorktreeResultFrame,
    HostRunnerExitedFrame,
    HostRunnerStatusFrame,
    HostRunnerStatusResultFrame,
    HostSkillContentFrame,
    HostSkillContentResultFrame,
    HostSkillsFrame,
    HostSkillsResultFrame,
    HostStatFrame,
    HostStatResultFrame,
    HostStopRunnerFrame,
    HostStopRunnerResultFrame,
    HostStoreSecretFrame,
    HostStoreSecretResultFrame,
    ImportLocalSessionChunkAssembler,
    ImportSessionChunkingUnsupportedError,
    classify_launch_refusal,
    decode_host_frame,
    encode_host_frame,
    encode_import_local_session_frames,
    frame_for_server,
    parse_server_capabilities,
    workspace_missing_message,
)


def test_a_copy_result_names_at_most_a_page_of_sites_whatever_the_host_sends() -> None:
    """The receiver's own bound: a long list is cut before it's checked or copied."""
    from omnigent.host.frames import (
        MAX_REPORTED_COPY_SITES,
        HostChromeCopySignInsResultFrame,
    )

    sites = [f"site{index}.example" for index in range(MAX_REPORTED_COPY_SITES * 4)]
    decoded = decode_host_frame(
        encode_host_frame(
            HostChromeCopySignInsResultFrame(
                request_id="r1",
                status="ok",
                copied=len(sites),
                domains=sites,
                domains_copied=sites,
                domains_rejected=sites,
                sites_total=len(sites),
                sites_copied_total=len(sites),
            )
        )
    )
    assert isinstance(decoded, HostChromeCopySignInsResultFrame)
    assert decoded.domains == decoded.domains_copied == sites[:MAX_REPORTED_COPY_SITES]
    assert len(decoded.domains_rejected) == MAX_REPORTED_COPY_SITES
    assert (decoded.sites_total, decoded.sites_copied_total) == (len(sites), len(sites))


def test_import_local_frames_round_trip() -> None:
    """Request, per-session, and done frames survive the tunnel (title + source)."""
    request = decode_host_frame(
        encode_host_frame(
            HostImportLocalFrame(
                request_id="req_imp",
                source="claude",
                limit=3,
                allow_session_chunks=True,
            )
        )
    )
    assert request == HostImportLocalFrame(
        request_id="req_imp", source="claude", limit=3, allow_session_chunks=True
    )

    exact_request = decode_host_frame(
        encode_host_frame(
            HostImportLocalByIdFrame(
                request_id="req_exact",
                source="codex",
                session_id="0198d07d-session",
                allow_session_chunks=True,
            )
        )
    )
    assert exact_request == HostImportLocalByIdFrame(
        request_id="req_exact",
        source="codex",
        session_id="0198d07d-session",
        allow_session_chunks=True,
    )

    legacy_request = decode_host_frame(
        json.dumps(
            {
                "kind": "host.import_local",
                "request_id": "req_legacy",
                "source": "claude",
                "limit": 1,
            }
        )
    )
    assert isinstance(legacy_request, HostImportLocalFrame)
    assert legacy_request.allow_session_chunks is False

    session = decode_host_frame(
        encode_host_frame(
            HostImportLocalSessionFrame(
                request_id="req_imp",
                total=2,
                session=HostImportedLocalSession(
                    external_session_id="s1",
                    workspace="/repo",
                    items=[{"type": "message", "response_id": "r", "data": {}}],
                    title="My renamed thread",
                    source="claude",
                ),
            )
        )
    )
    assert isinstance(session, HostImportLocalSessionFrame)
    assert session.total == 2
    assert session.session.external_session_id == "s1"
    assert session.session.title == "My renamed thread"
    assert session.session.source == "claude"

    # A session with no title round-trips as null (not an error).
    null_title = decode_host_frame(
        encode_host_frame(
            HostImportLocalSessionFrame(
                request_id="req_imp",
                total=2,
                session=HostImportedLocalSession(
                    external_session_id="s2", workspace=None, items=[], title=None, source="codex"
                ),
            )
        )
    )
    assert isinstance(null_title, HostImportLocalSessionFrame)
    assert null_title.session.title is None

    done = decode_host_frame(
        encode_host_frame(HostImportLocalDoneFrame(request_id="req_imp", status="ok"))
    )
    assert isinstance(done, HostImportLocalDoneFrame)
    assert done.status == "ok" and done.error is None
    assert done.failed == 0

    # The done frame carries the host-side unreadable count so the server's
    # tally covers sessions that never produced a frame.
    done_failed = decode_host_frame(
        encode_host_frame(HostImportLocalDoneFrame(request_id="req_imp", status="ok", failed=2))
    )
    assert isinstance(done_failed, HostImportLocalDoneFrame)
    assert done_failed.failed == 2


@pytest.mark.parametrize(
    "frame",
    [
        HostSkillsFrame(request_id="req_skills", harness="claude-native", path="~/my project"),
        HostSkillsFrame(
            request_id="filtered", harness="claude-sdk", path="/repo", skills_filter=["review"]
        ),
        HostSkillsFrame(
            request_id="hermetic", harness="claude-sdk", path="/repo", skills_filter="none"
        ),
        HostSkillsResultFrame(
            request_id="req_skills",
            status="ok",
            skills=[{"name": "toolkit:review", "description": "Review changes"}],
        ),
        HostSkillsResultFrame(
            request_id="req_skills",
            status="ok",
            skills=[
                {
                    "name": "asd-ste100",
                    "description": "Write in Simplified Technical English",
                    "display_name": "Simplified Technical English (ASD-STE100)",
                }
            ],
        ),
        HostSkillsFrame(
            request_id="session",
            harness="session",
            path="/workspace",
            session_id="conv",
            agent_id="agent",
            agent_version="2",
            sub_agent_name="child",
            session_skills=["setup-project"],
        ),
        HostSkillsResultFrame(request_id="session", status="ok", session_id="conv"),
        HostSkillsResultFrame(request_id="filtered", status="ok", agent_id="agent"),
        HostSkillsResultFrame(request_id="req_skills", status="ok"),
        HostSkillsResultFrame(
            request_id="req_skills",
            status="ok",
            skills=[{"name": "review", "description": "Review changes"}],
            warnings=["Codex plugin skills unavailable: `codex plugin list` exited 1"],
        ),
        HostSkillsResultFrame(
            request_id="req_skills",
            status="failed",
            error_code="invalid_path",
            error="path must be absolute",
        ),
    ],
)
def test_skills_frames_round_trip(frame: HostSkillsFrame | HostSkillsResultFrame) -> None:
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_skills_result_from_an_older_host_is_a_complete_catalog() -> None:
    frame = decode_host_frame(
        json.dumps({"kind": "host.skills_result", "request_id": "r", "status": "ok"})
    )
    assert isinstance(frame, HostSkillsResultFrame)
    assert frame.warnings == []


@pytest.mark.parametrize("warnings", ["codex", [1], [None]])
def test_skills_result_rejects_malformed_warnings(warnings: object) -> None:
    with pytest.raises(ValueError, match="warnings"):
        decode_host_frame(
            json.dumps(
                {
                    "kind": "host.skills_result",
                    "request_id": "r",
                    "status": "ok",
                    "warnings": warnings,
                }
            )
        )


@pytest.mark.parametrize(
    "skills",
    [
        {},
        ["review"],
        [{"name": "review"}],
        [{"name": 1, "description": "x"}],
        [{"name": "review", "description": "x", "display_name": 1}],
    ],
)
def test_skills_result_rejects_malformed_catalog(skills: object) -> None:
    with pytest.raises(ValueError):
        decode_host_frame(
            json.dumps(
                {"kind": "host.skills_result", "request_id": "r", "status": "ok", "skills": skills}
            )
        )


@pytest.mark.parametrize(
    "frame",
    [
        HostMcpServersFrame(request_id="req_mcp"),
        HostMcpServersResultFrame(request_id="req_mcp", status="ok"),
        HostMcpServersResultFrame(
            request_id="req_mcp",
            status="ok",
            mcp_servers=[
                {"name": "github", "harness": "claude", "transport": "stdio", "scope": "user"},
                {
                    "name": "figma",
                    "harness": "cursor",
                    "transport": "http",
                    "scope": "user",
                    "plugin": "figma",
                    "url_host": "mcp.figma.com",
                },
            ],
        ),
        HostMcpServersResultFrame(request_id="req_mcp", status="failed", error="boom"),
    ],
)
def test_mcp_servers_frames_round_trip(
    frame: HostMcpServersFrame | HostMcpServersResultFrame,
) -> None:
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_a_managed_server_still_reads_as_user_scope_for_an_older_server() -> None:
    """``scope`` is a closed set on the server side, so managed-ness travels beside it.

    An older server pins ``scope`` to ``"user"`` and would reject the whole inventory
    for any other value, hiding every server on an upgraded host.
    """
    from typing import Literal

    from pydantic import BaseModel

    class OldMcpServerSummary(BaseModel):
        """The model as it stands on a server that predates this field."""

        name: str
        harness: str
        transport: Literal["stdio", "http"]
        scope: Literal["user"]
        plugin: str | None = None
        source_id: str | None = None
        url_host: str | None = None

    wire = {
        "name": "linear",
        "harness": "claude",
        "transport": "http",
        "scope": "user",
        "managed": "true",
    }
    frame = decode_host_frame(
        json.dumps(
            {
                "kind": "host.mcp_servers_result",
                "request_id": "r",
                "status": "ok",
                "mcp_servers": [wire],
            }
        )
    )
    assert isinstance(frame, HostMcpServersResultFrame)
    assert frame.mcp_servers == [wire]
    # The extra key is ignored rather than fatal, because Pydantic ignores unknown fields.
    assert OldMcpServerSummary.model_validate(frame.mcp_servers[0]).scope == "user"


def test_mcp_servers_result_carries_account_state_through_the_tunnel() -> None:
    """Account state must survive encode/decode, or `/mcp` never sees it."""
    frame = HostMcpServersResultFrame(
        "r",
        "ok",
        mcp_servers=[
            {
                "name": "linear",
                "harness": "claude",
                "transport": "http",
                "scope": "user",
                "auth_status": "sign_in_required",
                "sign_in_url": "https://auth.example.com/start?state=abc",
            }
        ],
    )
    assert decode_host_frame(encode_host_frame(frame)) == frame


@pytest.mark.parametrize(
    "reported,expected",
    [
        ({"auth_status": "connected"}, {"auth_status": "connected"}),
        # A URL is only passed on while sign-in is due, and only when a browser opens it.
        (
            {"auth_status": "connected", "sign_in_url": "https://a.b/go"},
            {"auth_status": "connected"},
        ),
        (
            {"auth_status": "sign_in_required", "sign_in_url": "javascript:alert(1)"},
            {"auth_status": "sign_in_required"},
        ),
        (
            {"auth_status": "sign_in_required", "sign_in_url": "//auth.example.com/go"},
            {"auth_status": "sign_in_required"},
        ),
        # Credentials in the URL would be published to the browser and sit in the DOM.
        (
            {
                "auth_status": "sign_in_required",
                "sign_in_url": "https://user:pw@auth.example.com/go",
            },
            {"auth_status": "sign_in_required"},
        ),
        (
            {"auth_status": "sign_in_required", "sign_in_url": "https:// auth.example.com/go"},
            {"auth_status": "sign_in_required"},
        ),
        (
            {"auth_status": "sign_in_required", "sign_in_url": "https://auth.example.com/go\n"},
            {"auth_status": "sign_in_required"},
        ),
        (
            {"auth_status": "sign_in_required", "sign_in_url": "https:///go"},
            {"auth_status": "sign_in_required"},
        ),
        # urlsplit raises on an unclosed IPv6 literal; that must not reject the frame.
        (
            {"auth_status": "sign_in_required", "sign_in_url": "http://[::1"},
            {"auth_status": "sign_in_required"},
        ),
        (
            {"auth_status": "sign_in_required", "sign_in_url": 7},
            {"auth_status": "sign_in_required"},
        ),
        # A state this build does not know degrades to "nothing reported".
        ({"auth_status": "expired", "sign_in_url": "https://a.b/go"}, {}),
        ({"auth_status": None}, {}),
        ({}, {}),
    ],
)
def test_mcp_servers_result_validates_reported_account_state(
    reported: dict[str, object], expected: dict[str, str]
) -> None:
    server = {"name": "linear", "harness": "claude", "transport": "http", "scope": "user"}
    frame = decode_host_frame(
        json.dumps(
            {
                "kind": "host.mcp_servers_result",
                "request_id": "r",
                "status": "ok",
                "mcp_servers": [{**server, **reported}],
            }
        )
    )
    assert isinstance(frame, HostMcpServersResultFrame)
    assert frame.mcp_servers == [{**server, **expected}]


def test_mcp_servers_result_keeps_only_allow_listed_fields() -> None:
    frame = decode_host_frame(
        json.dumps(
            {
                "kind": "host.mcp_servers_result",
                "request_id": "r",
                "status": "ok",
                "mcp_servers": [
                    {
                        "name": "github",
                        "harness": "claude",
                        "transport": "stdio",
                        "scope": "user",
                        "env": {"TOKEN": "secret"},
                        "command": "secret",
                    }
                ],
            }
        )
    )
    assert isinstance(frame, HostMcpServersResultFrame)
    assert frame.mcp_servers == [
        {"name": "github", "harness": "claude", "transport": "stdio", "scope": "user"}
    ]


@pytest.mark.parametrize(
    "servers", [{}, ["github"], [{"name": "github"}], [{"name": 1, "harness": "claude"}]]
)
def test_mcp_servers_result_rejects_malformed_inventory(servers: object) -> None:
    with pytest.raises(ValueError):
        decode_host_frame(
            json.dumps(
                {
                    "kind": "host.mcp_servers_result",
                    "request_id": "r",
                    "status": "ok",
                    "mcp_servers": servers,
                }
            )
        )


def test_import_local_session_chunk_frame_round_trip() -> None:
    """A session slice survives the tunnel with its ordering metadata."""
    chunk = decode_host_frame(
        encode_host_frame(
            HostImportLocalSessionChunkFrame(
                request_id="req_imp", total=3, seq=2, last=True, data='{"partial": tru'
            )
        )
    )
    assert chunk == HostImportLocalSessionChunkFrame(
        request_id="req_imp", total=3, seq=2, last=True, data='{"partial": tru'
    )


def _session_with_payload(payload: str) -> HostImportedLocalSession:
    """A one-item session whose size is driven by *payload*."""
    return HostImportedLocalSession(
        external_session_id="s_big",
        workspace="/repo",
        items=[{"type": "message", "response_id": "r1", "data": {"text": payload}}],
        title="big session",
        source="claude",
    )


def test_encode_import_local_session_frames_small_session_is_one_frame() -> None:
    """A session under the chunk threshold rides in one whole-session frame."""
    frames = list(
        encode_import_local_session_frames(
            "req_one", 1, _session_with_payload("hi"), allow_chunks=True
        )
    )

    assert len(frames) == 1
    decoded = decode_host_frame(frames[0])
    assert isinstance(decoded, HostImportLocalSessionFrame)
    assert decoded.session.external_session_id == "s_big"


def test_encode_import_local_session_frames_preserves_legacy_framing() -> None:
    """An older server still receives a 10 MiB session as one legacy frame."""

    frames = list(
        encode_import_local_session_frames(
            "req_legacy",
            1,
            _session_with_payload("x" * (10 * 1024 * 1024)),
            allow_chunks=False,
        )
    )

    assert len(frames) == 1
    assert isinstance(decode_host_frame(frames[0]), HostImportLocalSessionFrame)


def test_encode_import_local_session_frames_rejects_unsafe_legacy_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session beyond an older server's cap fails before dropping the tunnel."""
    monkeypatch.setattr("omnigent.host.frames.IMPORT_SESSION_CHUNK_CHARS", 64)
    monkeypatch.setattr("omnigent.host.frames.RUNNER_TUNNEL_MAX_MESSAGE_BYTES", 128)

    with pytest.raises(ImportSessionChunkingUnsupportedError):
        list(
            encode_import_local_session_frames(
                "req_legacy", 1, _session_with_payload("x" * 500), allow_chunks=False
            )
        )


def test_encode_import_local_session_frames_slices_oversized_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversized session is sliced into ordered chunk frames that reassemble."""
    monkeypatch.setattr("omnigent.host.frames.IMPORT_SESSION_CHUNK_CHARS", 64)
    session = dataclasses.replace(_session_with_payload("x" * 500), archived=True)

    frames = [
        decode_host_frame(text)
        for text in encode_import_local_session_frames("req_big", 2, session, allow_chunks=True)
    ]

    assert len(frames) > 1
    assert all(isinstance(f, HostImportLocalSessionChunkFrame) for f in frames)
    assert [f.seq for f in frames] == list(range(len(frames)))
    assert [f.last for f in frames] == [False] * (len(frames) - 1) + [True]
    assert all(f.request_id == "req_big" and f.total == 2 for f in frames)
    # Every slice respects the configured size, so no frame can grow past
    # the tunnel's message cap however large the session is.
    assert all(len(f.data) <= 64 for f in frames)

    assembler = ImportLocalSessionChunkAssembler()
    reassembled = [assembler.add(f) for f in frames]
    assert reassembled[:-1] == [None] * (len(frames) - 1)
    assert reassembled[-1] == session
    assert reassembled[-1].archived is True


def _session_json(session: HostImportedLocalSession) -> str:
    """The wire ``session`` object a chunked stream reassembles into."""
    return json.dumps(
        {
            "external_session_id": session.external_session_id,
            "workspace": session.workspace,
            "items": session.items,
            "title": session.title,
            "source": session.source,
        }
    )


def test_chunk_assembler_fails_corrupt_sequence_once_then_recovers() -> None:
    """A slice gap fails that session as soon as it is seen; the next session assembles."""
    assembler = ImportLocalSessionChunkAssembler()
    with pytest.raises(ValueError, match="out of order"):
        assembler.add(
            HostImportLocalSessionChunkFrame(request_id="r", total=1, seq=1, last=False, data="{}")
        )
    # Already reported once: the failed session's remaining slices are skipped.
    assert assembler.in_progress is False
    assert (
        assembler.add(
            HostImportLocalSessionChunkFrame(request_id="r", total=1, seq=2, last=True, data="")
        )
        is None
    )

    session = _session_with_payload("ok")
    session_json = _session_json(session)
    half = len(session_json) // 2
    assert (
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=1, seq=0, last=False, data=session_json[:half]
            )
        )
        is None
    )
    assert (
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=1, seq=1, last=True, data=session_json[half:]
            )
        )
        == session
    )


def test_chunk_assembler_starts_new_session_after_truncated_one() -> None:
    """A first slice arriving mid-session flags the unfinished predecessor and starts fresh."""
    assembler = ImportLocalSessionChunkAssembler()
    session = _session_with_payload("ok")
    session_json = _session_json(session)
    half = len(session_json) // 2
    opening = HostImportLocalSessionChunkFrame(
        request_id="r", total=2, seq=0, last=False, data=session_json[:half]
    )
    assert assembler.add(opening) is None
    assert assembler.in_progress is True

    # The predecessor never sent its final slice; the caller counts it as failed.
    assert assembler.opens_new_session(opening) is True
    assert assembler.add(opening) is None
    assert assembler.buffered_chars == half
    assert (
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=2, seq=1, last=True, data=session_json[half:]
            )
        )
        == session
    )

    # A session that already failed is not flagged again at the next boundary.
    with pytest.raises(ValueError, match="out of order"):
        assembler.add(
            HostImportLocalSessionChunkFrame(request_id="r", total=2, seq=3, last=False, data="{")
        )
    assert assembler.opens_new_session(opening) is False


def test_chunk_assembler_rejects_non_ascii_slice() -> None:
    """Slices are json.dumps output, so a non-ASCII slice fails the session unbuffered."""
    assembler = ImportLocalSessionChunkAssembler()
    with pytest.raises(ValueError, match="non-ASCII"):
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=1, seq=0, last=False, data='{"title": "café"'
            )
        )
    assert assembler.buffered_chars == 0
    assert assembler.in_progress is False


def test_chunk_assembler_enforces_connection_budget() -> None:
    """A slice that would push the connection past its shared cap fails the session."""
    assembler = ImportLocalSessionChunkAssembler(max_chars=100)
    assert (
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=1, seq=0, last=False, data="x" * 8
            ),
            budget=10,
        )
        is None
    )
    with pytest.raises(ValueError, match="exceeds"):
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=1, seq=1, last=False, data="x" * 8
            ),
            budget=10,
        )
    assert assembler.buffered_chars == 0


def test_chunk_assembler_enforces_size_cap() -> None:
    """A chunked session past the reassembly cap fails without buffering it."""
    assembler = ImportLocalSessionChunkAssembler(max_chars=10)
    assert (
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=1, seq=0, last=False, data="x" * 8
            )
        )
        is None
    )
    with pytest.raises(ValueError, match="exceeds"):
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=1, seq=1, last=True, data="x" * 8
            )
        )


def test_chunk_assembler_contains_recursive_json_failure() -> None:
    """Deeply nested JSON fails one session and leaves the assembler reusable."""
    assembler = ImportLocalSessionChunkAssembler()
    nested = "[" * 10_000 + "0" + "]" * 10_000

    with pytest.raises(ValueError, match="not valid JSON"):
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=2, seq=0, last=True, data=nested
            )
        )

    session = _session_with_payload("ok")
    encoded = json.dumps(
        {
            "external_session_id": session.external_session_id,
            "workspace": session.workspace,
            "items": session.items,
            "title": session.title,
            "source": session.source,
        }
    )
    assert (
        assembler.add(
            HostImportLocalSessionChunkFrame(
                request_id="r", total=2, seq=0, last=True, data=encoded
            )
        )
        == session
    )


def test_model_options_frames_round_trip() -> None:
    """Pre-launch model catalogs survive both directions of the host tunnel."""
    request = decode_host_frame(
        encode_host_frame(
            HostModelOptionsFrame(request_id="req_models", harness="claude-native"),
        )
    )
    assert request == HostModelOptionsFrame(
        request_id="req_models",
        harness="claude-native",
    )

    result = decode_host_frame(
        encode_host_frame(
            HostModelOptionsResultFrame(
                request_id="req_models",
                status="ok",
                models=[
                    {
                        "id": "sonnet",
                        "model": "system.ai.claude-sonnet-4-6[1m]",
                        "displayName": "Sonnet 4.6",
                    }
                ],
            )
        )
    )
    assert isinstance(result, HostModelOptionsResultFrame)
    assert result.models == [
        {
            "id": "sonnet",
            "model": "system.ai.claude-sonnet-4-6[1m]",
            "displayName": "Sonnet 4.6",
        }
    ]
    # Absent from an older host's payload, and present when it reports the
    # endpoint's wider catalog.
    assert result.routable_models == []
    with_routable = decode_host_frame(
        encode_host_frame(
            HostModelOptionsResultFrame(
                request_id="req_models",
                status="ok",
                routable_models=["system.ai.claude-opus-5", "system.ai.claude-opus-4-8"],
            )
        )
    )
    assert isinstance(with_routable, HostModelOptionsResultFrame)
    assert with_routable.routable_models == [
        "system.ai.claude-opus-5",
        "system.ai.claude-opus-4-8",
    ]
    # A forced re-check and a failed lookup's reason cross the tunnel; older peers omit both.
    forced = decode_host_frame(
        encode_host_frame(
            HostModelOptionsFrame(request_id="req_models", harness="claude-native", refresh=True)
        )
    )
    assert forced == HostModelOptionsFrame(
        request_id="req_models", harness="claude-native", refresh=True
    )
    plain_wire = encode_host_frame(
        HostModelOptionsFrame(request_id="req_models", harness="claude-native")
    )
    assert {"refresh", "accepts_pending"}.isdisjoint(json.loads(plain_wire))
    newer_server = decode_host_frame(
        encode_host_frame(
            HostModelOptionsFrame(
                request_id="req_models", harness="claude-native", accepts_pending=True
            )
        )
    )
    assert isinstance(newer_server, HostModelOptionsFrame) and newer_server.accepts_pending

    pending = HostModelOptionsResultFrame(
        request_id="req_models",
        status="failed",
        error="Loading models…",
        reason="probe_pending",
        retry_after_s=5.0,
    )
    assert decode_host_frame(encode_host_frame(pending)) == pending
    older_host = decode_host_frame(
        encode_host_frame(
            HostModelOptionsResultFrame(request_id="req_models", status="failed", error="x")
        )
    )
    assert isinstance(older_host, HostModelOptionsResultFrame)
    assert (older_host.reason, older_host.retry_after_s) == (None, None)


def test_encode_injects_traceparent_under_active_span(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Encoding a host frame inside an active span stamps a W3C
    ``traceparent`` into the JSON envelope so the Host Daemon ↔ Server
    boundary joins the distributed trace; with no span active the wire
    form is unchanged (byte-for-byte wire-compatible), and decode always
    ignores the extra envelope key.
    """
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.trace import TracerProvider

    frame = HostLaunchRunnerFrame(
        request_id="req_1",
        binding_token="tok",
        workspace="/tmp/ws",
        harness="claude-sdk",
    )

    # No active span: no traceparent added.
    assert "traceparent" not in json.loads(encode_host_frame(frame))

    provider = TracerProvider()
    # monkeypatch restores the global provider, so later tests keep the no-op one.
    monkeypatch.setattr(otel_trace, "_TRACER_PROVIDER", provider)
    monkeypatch.setattr(otel_trace._TRACER_PROVIDER_SET_ONCE, "_done", True)
    tracer = otel_trace.get_tracer("tests.host.frames")
    with tracer.start_as_current_span("rest"):
        encoded = encode_host_frame(frame)

    payload = json.loads(encoded)
    assert "traceparent" in payload
    # The extra envelope key must not break decoding back to the dataclass.
    decoded = decode_host_frame(encoded)
    assert isinstance(decoded, HostLaunchRunnerFrame)
    assert decoded.request_id == "req_1"
    assert decoded.workspace == "/tmp/ws"


def test_hello_frame_round_trip() -> None:
    """
    Verify HostHelloFrame survives encode → decode.

    If any field is dropped or garbled, the host tunnel would
    register with wrong capabilities or fail to reconcile
    runners on reconnect.
    """
    original = HostHelloFrame(
        version="0.1.0",
        frame_protocol_version=1,
        name="corey-laptop",
        runners=["runner_token_aaa", "runner_token_bbb"],
        workspace_file_mentions={"acp:coder": True},
        interactive_shells=["zsh", "bash"],
        connection_id="host-connection-1",
        workspace_socket="/tmp/omnigent-workspace-x/workspace.sock",
        workspace_token_key="key-abc",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.version == "0.1.0"
    assert decoded.frame_protocol_version == 1
    assert decoded.name == "corey-laptop"
    assert decoded.runners == ["runner_token_aaa", "runner_token_bbb"]
    assert decoded.workspace_file_mentions == {"acp:coder": True}
    assert decoded.interactive_shells == ["zsh", "bash"]
    assert decoded.connection_id == "host-connection-1"
    assert decoded.workspace_socket == "/tmp/omnigent-workspace-x/workspace.sock"
    assert decoded.workspace_token_key == "key-abc"
    # The signing key must never reach a log line through the frame's repr.
    assert "key-abc" not in repr(decoded)


def test_hello_frame_without_interactive_shells_is_backward_compatible() -> None:
    """An older host hello leaves its shell inventory unknown."""
    decoded = decode_host_frame(
        json.dumps(
            {
                "kind": "host.hello",
                "version": "0.1.0",
                "frame_protocol_version": 1,
                "name": "old-host",
            }
        )
    )
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.interactive_shells is None
    assert decoded.workspace_file_mentions is None
    # An older host advertises no capabilities — the server must read this as an
    # empty set (feature unsupported), not choke on the missing key.
    assert decoded.capabilities == []
    assert decoded.connection_id is None
    assert decoded.workspace_socket is None
    assert decoded.workspace_token_key is None
    assert decoded.process_age_ms is None


def test_hello_frame_process_age_tolerates_older_and_newer_peers() -> None:
    """The first-hello process age round-trips and never refuses a hello."""
    hello = HostHelloFrame(
        version="0.1.0", frame_protocol_version=1, name="sandbox", process_age_ms=850
    )
    encoded = json.loads(encode_host_frame(hello))
    assert encoded["process_age_ms"] == 850
    decoded = decode_host_frame(json.dumps(encoded))
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.process_age_ms == 850
    # A reconnect's hello omits the key, the same wire shape an older host sends.
    reconnect = HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="sandbox")
    assert "process_age_ms" not in json.loads(encode_host_frame(reconnect))
    # An older server reads a newer hello this way: keys it does not know are ignored.
    assert decode_host_frame(json.dumps({**encoded, "not_a_known_field": 1})) == decoded
    # Diagnostic only, so a malformed age is dropped rather than refusing the host.
    for malformed in ("850", 8.5, True):
        tolerated = decode_host_frame(json.dumps({**encoded, "process_age_ms": malformed}))
        assert isinstance(tolerated, HostHelloFrame)
        assert tolerated.process_age_ms is None


def test_hello_frame_capabilities_round_trip() -> None:
    """Advertised capability tokens survive encode → decode."""
    from omnigent.host.frames import (
        CAP_CODEX_SIDE_CHAT,
        CAP_CODEX_SIDE_CHAT_RESUME,
        HOST_CAPABILITIES,
    )

    assert CAP_CODEX_SIDE_CHAT_RESUME in HOST_CAPABILITIES

    original = HostHelloFrame(
        version="0.1.0",
        frame_protocol_version=1,
        name="new-host",
        capabilities=[CAP_CODEX_SIDE_CHAT, CAP_CODEX_SIDE_CHAT_RESUME],
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.capabilities == [CAP_CODEX_SIDE_CHAT, CAP_CODEX_SIDE_CHAT_RESUME]


def test_hello_frame_empty_runners() -> None:
    """
    Verify HostHelloFrame with no runners decodes to an empty list.

    First connect has no runners; the field must default cleanly.
    """
    original = HostHelloFrame(
        version="0.1.0",
        frame_protocol_version=1,
        name="laptop",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.runners == []


@pytest.mark.parametrize("recovery", [False, True])
def test_launch_runner_frame_round_trip(recovery: bool) -> None:
    """
    Verify HostLaunchRunnerFrame survives encode → decode.

    If binding_token is garbled, the runner would connect with
    a wrong identity and the session binding would fail.
    """
    original = HostLaunchRunnerFrame(
        request_id="req_001",
        binding_token="secret_token_xyz",
        workspace="/Users/corey/projects/frontend",
        session_id="conv_abc123",
        recovery=recovery,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostLaunchRunnerFrame)
    assert decoded.request_id == "req_001"
    assert decoded.binding_token == "secret_token_xyz"
    assert decoded.workspace == "/Users/corey/projects/frontend"
    assert decoded.session_id == "conv_abc123"
    assert decoded.recovery is recovery


def test_launch_runner_superseded_runner_ids_round_trip() -> None:
    """Named, empty, and absent supersession lists stay distinct on the wire."""
    for ids in (("runner_old",), ()):
        frame = HostLaunchRunnerFrame(
            request_id="req_s",
            binding_token="tok",
            workspace="/w",
            session_id="conv_s",
            superseded_runner_ids=ids,
        )
        assert decode_host_frame(encode_host_frame(frame)) == frame
    legacy = HostLaunchRunnerFrame(request_id="req_l", binding_token="tok", workspace="/w")
    assert "superseded_runner_ids" not in encode_host_frame(legacy)
    decoded = decode_host_frame(encode_host_frame(legacy))
    assert isinstance(decoded, HostLaunchRunnerFrame)
    assert decoded.superseded_runner_ids is None


def test_launch_runner_preserves_the_full_saved_inference_profile() -> None:
    config = {
        "providers": {
            "bifrost": {
                "kind": "gateway",
                "openai": {
                    "base_url": "https://gateway.example/v1",
                    "api_key_ref": "env:BIFROST_KEY",
                },
            },
            "unity": {"kind": "databricks", "connection": "databricks"},
        },
        "inference": {
            "harnesses": {
                "codex-native": {
                    "provider": "bifrost",
                    "default_model": "private/model[large]",
                    "model_allowlist": ["private/model[large]"],
                },
                "claude-native": {"provider": "unity"},
            }
        },
    }
    frame = HostLaunchRunnerFrame(
        request_id="profile-launch",
        binding_token="runner-binding",
        workspace="/workspace",
        session_id="profile-session",
        harness="codex-native",
        inference_config=config,
    )
    decoded = decode_host_frame(encode_host_frame(frame))
    assert decoded == frame
    assert isinstance(decoded, HostLaunchRunnerFrame)
    assert decoded.inference_config == config


@pytest.mark.parametrize("inference_config", [[], "invalid", False, 1])
def test_launch_runner_rejects_malformed_inference_config(inference_config: object) -> None:
    with pytest.raises(ValueError, match="inference_config"):
        decode_host_frame(
            json.dumps(
                {
                    "kind": "host.launch_runner",
                    "request_id": "bad-profile",
                    "binding_token": "runner-binding",
                    "workspace": "/workspace",
                    "inference_config": inference_config,
                }
            )
        )


def test_launch_runner_result_frame_success_round_trip() -> None:
    """
    Verify HostLaunchRunnerResultFrame (success) survives
    encode → decode.

    The server awaits this frame to confirm the runner was
    spawned. If status or runner_id is wrong, the binding
    flow stalls or binds the wrong runner.
    """
    original = HostLaunchRunnerResultFrame(
        request_id="req_001",
        status="launched",
        runner_id="runner_token_abc",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostLaunchRunnerResultFrame)
    assert decoded.request_id == "req_001"
    assert decoded.status == "launched"
    assert decoded.runner_id == "runner_token_abc"
    assert decoded.error is None


def test_launch_runner_result_frame_failure_round_trip() -> None:
    """
    Verify HostLaunchRunnerResultFrame (failure) preserves the
    error message.

    If error is dropped, the server can't report why the launch
    failed to the user.
    """
    original = HostLaunchRunnerResultFrame(
        request_id="req_001",
        status="failed",
        error="workspace path does not exist",
        error_code=WORKSPACE_MISSING_ERROR_CODE,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostLaunchRunnerResultFrame)
    assert decoded.status == "failed"
    assert decoded.runner_id is None
    assert decoded.error == "workspace path does not exist"
    assert decoded.error_code == WORKSPACE_MISSING_ERROR_CODE


def test_hello_frame_configured_harnesses_round_trip() -> None:
    """
    Verify the hello frame's configured_harnesses map survives
    encode → decode with exact values.

    If a key or bool is dropped/garbled, the server would persist
    a wrong readiness map and the web picker would warn about the
    wrong harnesses (or miss a real warning).
    """
    original = HostHelloFrame(
        version="0.1.0",
        frame_protocol_version=1,
        name="corey-laptop",
        configured_harnesses={"claude-sdk": True, "codex": "needs-auth"},
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostHelloFrame)
    # Exact map equality: both the True and the False must survive —
    # False is the actionable "warn the user" value.
    assert decoded.configured_harnesses == {"claude-sdk": True, "codex": "needs-auth"}


def test_hello_and_readiness_frames_round_trip_harness_accounts() -> None:
    accounts = {
        "codex": {
            "kind": "chatgpt",
            "email": "person@example.test",
            "plan": "pro",
            "expired": False,
        }
    }
    hello = decode_host_frame(
        encode_host_frame(
            HostHelloFrame(
                version="0.1.0",
                frame_protocol_version=1,
                name="laptop",
                configured_harnesses={"codex": True},
                harness_accounts=accounts,
            )
        )
    )
    assert isinstance(hello, HostHelloFrame)
    assert hello.harness_accounts == accounts

    readiness = decode_host_frame(
        encode_host_frame(
            HostHarnessReadinessFrame(
                configured_harnesses={"codex": True},
                harness_accounts=accounts,
            )
        )
    )
    assert isinstance(readiness, HostHarnessReadinessFrame)
    assert readiness.harness_accounts == accounts


def test_legacy_hello_without_harness_accounts_decodes_to_none() -> None:
    decoded = decode_host_frame(
        json.dumps(
            {
                "kind": "host.hello",
                "version": "0.1.0",
                "frame_protocol_version": 1,
                "name": "old-host",
            }
        )
    )
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.harness_accounts is None


def test_harness_login_frames_round_trip() -> None:
    frames = [
        HostHarnessLoginFrame(request_id="start-1", harness="codex", login_id="login-1"),
        HostHarnessLoginResultFrame(
            request_id="start-1",
            status="ok",
            login_id="login-1",
            verification_url="https://example.test/device",
            user_code="ABCD-EFGH",
            expires_at=1234,
        ),
        HostHarnessLoginCancelFrame(request_id="cancel-1", login_id="login-1"),
        HostHarnessLoginCancelResultFrame(request_id="cancel-1", status="ok"),
        HostHarnessLoginCompletedFrame(
            login_id="login-1",
            success=True,
            expired=False,
            configured_harnesses={"codex": True},
            harness_accounts={"codex": {"kind": "chatgpt", "expired": False}},
        ),
        HostHarnessLogoutFrame(request_id="logout-1", harness="codex"),
        HostHarnessLogoutResultFrame(
            request_id="logout-1",
            status="ok",
            configured_harnesses={"codex": "needs-auth"},
            harness_accounts={"codex": {"kind": "unknown", "expired": True}},
        ),
    ]

    assert [decode_host_frame(encode_host_frame(frame)) for frame in frames] == frames


def test_connection_error_frame_round_trip() -> None:
    """Connection errors preserve the server stage and exception message."""
    original = HostConnectionErrorFrame(
        stage="registration",
        error="[Errno 13] Permission denied",
        retryable=False,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert decoded == original


def test_harness_readiness_frame_round_trip() -> None:
    """Verify a live readiness refresh survives encode and decode."""
    original = HostHarnessReadinessFrame(
        configured_harnesses={"pi": True, "codex": "needs-auth"},
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostHarnessReadinessFrame)
    assert decoded.configured_harnesses == {"pi": True, "codex": "needs-auth"}


def test_tmux_unavailable_readiness_survives_hello_and_live_refresh() -> None:
    """A native harness blocked on tmux reaches the server instead of being dropped."""
    configured = {"claude-native": "tmux-unavailable", "claude-sdk": True}
    hello = decode_host_frame(
        encode_host_frame(
            HostHelloFrame(
                version="0.1.0",
                frame_protocol_version=1,
                name="laptop",
                configured_harnesses=configured,
            )
        )
    )
    refresh = decode_host_frame(
        encode_host_frame(HostHarnessReadinessFrame(configured_harnesses=configured))
    )
    assert isinstance(hello, HostHelloFrame)
    assert isinstance(refresh, HostHarnessReadinessFrame)
    assert hello.configured_harnesses == configured
    assert refresh.configured_harnesses == configured


_ReadinessFrame = (
    HostHelloFrame
    | HostHarnessReadinessFrame
    | HostInstallHarnessResultFrame
    | HostRefreshHarnessesResultFrame
    | HostHarnessLoginCompletedFrame
    | HostHarnessLogoutResultFrame
    | HostStoreSecretResultFrame
)
# Every frame class frame_for_server rewrites, built around one readiness map.
_READINESS_FRAME_FACTORIES: dict[
    str, Callable[[dict[str, HarnessAvailability]], _ReadinessFrame]
] = {
    "hello": lambda configured: HostHelloFrame(
        version="0.1.0", frame_protocol_version=1, name="laptop", configured_harnesses=configured
    ),
    "readiness": lambda configured: HostHarnessReadinessFrame(configured_harnesses=configured),
    "install_result": lambda configured: HostInstallHarnessResultFrame(
        request_id="req_1", status="ok", configured_harnesses=configured
    ),
    "refresh_result": lambda configured: HostRefreshHarnessesResultFrame(
        request_id="req_1", status="ok", configured_harnesses=configured
    ),
    "login_completed": lambda configured: HostHarnessLoginCompletedFrame(
        login_id="login_1", success=True, configured_harnesses=configured
    ),
    "logout_result": lambda configured: HostHarnessLogoutResultFrame(
        request_id="req_1", status="ok", configured_harnesses=configured
    ),
    "store_secret_result": lambda configured: HostStoreSecretResultFrame(
        request_id="req_1", status="ok", configured_harnesses=configured
    ),
}


@pytest.mark.parametrize("frame_kind", sorted(_READINESS_FRAME_FACTORIES))
def test_unresponsive_cli_readiness_stays_decodable_by_older_servers(
    frame_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older server still applies the other harnesses' readiness in the same update."""
    frame = _READINESS_FRAME_FACTORIES[frame_kind](
        {"pi": "cli-unresponsive", "codex": "binary-missing"}
    )
    encoded = encode_host_frame(frame)
    assert decode_host_frame(encoded) == frame

    legacy_payload = json.loads(encoded)
    legacy_payload.pop("cli_unresponsive_harnesses", None)
    monkeypatch.setattr(
        "omnigent.host.frames.is_harness_availability",
        lambda value: (
            isinstance(value, bool) or value in ("binary-missing", "needs-auth", "version-too-low")
        ),
    )
    legacy = decode_host_frame(json.dumps(legacy_payload))
    assert isinstance(legacy, type(frame))
    assert legacy.configured_harnesses == {"pi": "version-too-low", "codex": "binary-missing"}


@pytest.mark.parametrize("frame_kind", sorted(_READINESS_FRAME_FACTORIES))
@pytest.mark.parametrize(
    ("server_capabilities", "expected_native"),
    [(frozenset(), True), (frozenset({SERVER_CAP_TMUX_READINESS}), "tmux-unavailable")],
    ids=["older-server", "tmux-aware-server"],
)
def test_frame_for_server_down_maps_tmux_for_older_servers(
    frame_kind: str, server_capabilities: frozenset[str], expected_native: bool | str
) -> None:
    """An older server gets the pre-tmux-check ``True``; a tmux-aware server gets the new state."""
    frame = _READINESS_FRAME_FACTORIES[frame_kind](
        {"claude-native": "tmux-unavailable", "codex": True}
    )

    sent = frame_for_server(frame, server_capabilities)

    assert type(sent) is type(frame)
    assert isinstance(sent, _ReadinessFrame)
    assert sent.configured_harnesses == {"claude-native": expected_native, "codex": True}
    assert frame.configured_harnesses == {"claude-native": "tmux-unavailable", "codex": True}
    # The rewritten frame must still encode for the wire.
    encode_host_frame(sent)


def test_parse_server_capabilities_tolerates_spacing_and_absence() -> None:
    assert parse_server_capabilities(None) == frozenset()
    assert parse_server_capabilities(" tmux_readiness , future ,") == {"tmux_readiness", "future"}


def test_hello_frame_gateway_inference_round_trip() -> None:
    original = HostHelloFrame(
        version="0.1.0",
        frame_protocol_version=1,
        name="corey-laptop",
        configured_harnesses={"claude-native": True},
        gateway_inference={"claude-native": True, "codex": False},
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.gateway_inference == {"claude-native": True, "codex": False}


def test_hello_frame_absent_gateway_inference_decodes_to_none() -> None:
    encoded = json.dumps(
        {
            "kind": "host.hello",
            "version": "0.1.0",
            "frame_protocol_version": 1,
            "name": "corey-laptop",
        }
    )
    decoded = decode_host_frame(encoded)
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.gateway_inference is None


def test_hello_frame_drops_non_bool_gateway_inference_values() -> None:
    encoded = json.dumps(
        {
            "kind": "host.hello",
            "version": "0.1.0",
            "frame_protocol_version": 1,
            "name": "corey-laptop",
            "gateway_inference": {"codex": "maybe", "claude-native": True},
        }
    )
    decoded = decode_host_frame(encoded)
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.gateway_inference == {"claude-native": True}


def test_harness_readiness_frame_gateway_inference_round_trip() -> None:
    original = HostHarnessReadinessFrame(
        configured_harnesses={"codex": True},
        gateway_inference={"codex": True, "native-codex": True},
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostHarnessReadinessFrame)
    assert decoded.gateway_inference == {"codex": True, "native-codex": True}


def test_harness_readiness_frame_without_gateway_inference_is_none() -> None:
    encoded = json.dumps(
        {
            "kind": "host.harness_readiness",
            "configured_harnesses": {"codex": True},
        }
    )
    decoded = decode_host_frame(encoded)
    assert isinstance(decoded, HostHarnessReadinessFrame)
    assert decoded.gateway_inference is None


def test_harness_readiness_frame_drops_unknown_availability_per_entry() -> None:
    """A newer host's unknown state reads as not ready without losing the frame's other updates."""
    encoded = json.dumps(
        {
            "kind": "host.harness_readiness",
            "configured_harnesses": {
                "pi": "future-state",
                "codex": "needs-auth",
            },
            "gateway_inference": {"codex": True},
        }
    )

    decoded = decode_host_frame(encoded)

    assert isinstance(decoded, HostHarnessReadinessFrame)
    assert decoded.configured_harnesses == {"codex": "needs-auth"}
    assert decoded.gateway_inference == {"codex": True}


def test_harness_readiness_frame_rejects_only_unknown_availability() -> None:
    """A frame with no decodable entry cannot replace the live map with an empty one."""
    encoded = json.dumps(
        {"kind": "host.harness_readiness", "configured_harnesses": {"pi": "future-state"}}
    )

    with pytest.raises(ValueError, match="non-empty"):
        decode_host_frame(encoded)


def test_harness_readiness_frame_requires_object_map() -> None:
    """A malformed live refresh is rejected instead of clearing known readiness."""
    encoded = json.dumps(
        {
            "kind": "host.harness_readiness",
            "configured_harnesses": ["pi"],
        }
    )

    with pytest.raises(ValueError, match="requires a configured_harnesses object"):
        decode_host_frame(encoded)


def test_harness_readiness_frame_rejects_empty_map() -> None:
    """An empty refresh cannot erase the host's last complete readiness map."""
    encoded = json.dumps(
        {
            "kind": "host.harness_readiness",
            "configured_harnesses": {},
        }
    )

    with pytest.raises(ValueError, match="requires a non-empty configured_harnesses map"):
        decode_host_frame(encoded)


def test_hello_frame_legacy_payload_decodes_unknown_harnesses() -> None:
    """
    Verify a hello payload from an OLDER host (no configured_harnesses
    key) decodes with the field as None — "unknown", never a dict.

    If this decoded to {} or raised, every pre-upgrade host would
    either fail its handshake or read as "nothing configured" and
    spuriously warn on all agents.
    """
    legacy = json.dumps(
        {
            "kind": "host.hello",
            "version": "0.1.0",
            "frame_protocol_version": 1,
            "name": "old-laptop",
            "runners": [],
        }
    )
    decoded = decode_host_frame(legacy)
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.configured_harnesses is None


def test_hello_frame_non_dict_configured_harnesses_decodes_as_none() -> None:
    """
    Verify a malformed configured_harnesses value (not a JSON object)
    decodes as None instead of raising.

    The hello is the handshake frame — a peer sending a bad value for
    this advisory field must not break the whole tunnel connection.
    """
    malformed = json.dumps(
        {
            "kind": "host.hello",
            "version": "0.1.0",
            "frame_protocol_version": 1,
            "name": "laptop",
            "runners": [],
            "configured_harnesses": ["claude-sdk"],
        }
    )
    decoded = decode_host_frame(malformed)
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.configured_harnesses is None


def test_launch_runner_frame_harness_round_trip() -> None:
    """
    Verify the launch frame's harness field survives encode → decode.

    If harness is dropped, the host's pre-spawn configuration check
    silently never runs (None skips it) and unconfigured launches
    regress to dying inside the executor.
    """
    original = HostLaunchRunnerFrame(
        request_id="req_001",
        binding_token="secret_token_xyz",
        workspace="/Users/corey/projects/frontend",
        harness="claude-sdk",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostLaunchRunnerFrame)
    assert decoded.harness == "claude-sdk"


def test_launch_runner_frame_legacy_payload_decodes_harness_none() -> None:
    """
    Verify a launch payload from an OLDER server (no harness key)
    decodes with harness=None so the host skips the check (fail open).

    If this raised, a new host could not serve launches from an
    older server at all.
    """
    legacy = json.dumps(
        {
            "kind": "host.launch_runner",
            "request_id": "req_001",
            "binding_token": "tok",
            "workspace": "/w",
        }
    )
    decoded = decode_host_frame(legacy)
    assert isinstance(decoded, HostLaunchRunnerFrame)
    assert decoded.session_id is None
    assert decoded.harness is None


def test_launch_runner_result_frame_error_code_round_trip() -> None:
    """
    Verify the result frame's error_code survives encode → decode.

    The server keys its 412 mapping on this exact string — if it's
    dropped, an unconfigured-harness refusal degrades to the generic
    warn-and-return-200 path and the user never sees the
    `omnigent setup` recommendation.
    """
    original = HostLaunchRunnerResultFrame(
        request_id="req_001",
        status="failed",
        error="harness 'codex' is not configured",
        error_code=HARNESS_NOT_CONFIGURED_ERROR_CODE,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostLaunchRunnerResultFrame)
    assert decoded.error_code == "harness_not_configured"
    assert decoded.error == "harness 'codex' is not configured"


def test_launch_runner_result_frame_legacy_payload_decodes_error_code_none() -> None:
    """
    Verify a result payload from an OLDER host (no error_code key)
    decodes with error_code=None.

    None must mean "uncategorized failure" so the server keeps the
    existing generic failure handling for pre-upgrade hosts.
    """
    legacy = json.dumps(
        {
            "kind": "host.launch_runner_result",
            "request_id": "req_001",
            "status": "failed",
            "error": "boom",
        }
    )
    decoded = decode_host_frame(legacy)
    assert isinstance(decoded, HostLaunchRunnerResultFrame)
    assert decoded.error_code is None


def test_launch_runner_result_frame_workspace_recreated_round_trip() -> None:
    """
    Verify ``workspace_recreated`` survives encode → decode and reads as
    False from an OLDER host that never sends the key.

    The server persists its "workspace was recreated" notice off this flag;
    if it is dropped, the user is never told their directory is now empty.
    """
    original = HostLaunchRunnerResultFrame(
        request_id="req_001",
        status="launched",
        runner_id="runner_token_abc",
        workspace_recreated=True,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostLaunchRunnerResultFrame)
    assert decoded.workspace_recreated is True

    legacy = json.dumps(
        {
            "kind": "host.launch_runner_result",
            "request_id": "req_001",
            "status": "launched",
            "runner_id": "runner_token_abc",
        }
    )
    decoded_legacy = decode_host_frame(legacy)
    assert isinstance(decoded_legacy, HostLaunchRunnerResultFrame)
    assert decoded_legacy.workspace_recreated is False


def test_stop_runner_frame_round_trip() -> None:
    """
    Verify HostStopRunnerFrame survives encode → decode.

    If runner_id is garbled, the host would kill the wrong
    process.
    """
    original = HostStopRunnerFrame(
        request_id="req_002",
        runner_id="runner_token_abc",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStopRunnerFrame)
    assert decoded.request_id == "req_002"
    assert decoded.runner_id == "runner_token_abc"


def test_stop_runner_result_frame_round_trip() -> None:
    """
    Verify HostStopRunnerResultFrame survives encode → decode.
    """
    original = HostStopRunnerResultFrame(
        request_id="req_002",
        status="stopped",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStopRunnerResultFrame)
    assert decoded.request_id == "req_002"
    assert decoded.status == "stopped"
    assert decoded.error is None


@pytest.mark.parametrize("had_connected", [None, False, True])
def test_runner_exited_frame_round_trip(had_connected: bool | None) -> None:
    """
    Verify HostRunnerExitedFrame survives encode → decode.

    This frame carries the failure cause (exit code + log tail) from
    the host daemon to the server. A lossy round-trip here means a
    crashed runner's error is mangled or dropped before it ever
    reaches the waiting client.
    """
    original = HostRunnerExitedFrame(
        runner_id="runner_abc123",
        had_connected=had_connected,
        error=(
            "runner process exited with code 1 (log on host: ~/x.log)\n"
            "--- runner log tail ---\nRuntimeError: boom"
        ),
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostRunnerExitedFrame)
    assert decoded.runner_id == "runner_abc123"
    # The multi-line error (including the log tail) must survive intact.
    assert decoded.error == original.error
    assert decoded.had_connected is had_connected


def test_runner_exited_frame_missing_error_raises() -> None:
    """
    Verify a runner_exited frame without ``error`` fails to decode.

    ``error`` is the entire payload of this report — accepting a frame
    without it would record an empty cause and the client would fail
    with a blank message.
    """
    with pytest.raises(ValueError, match="missing required string field"):
        decode_host_frame('{"kind": "host.runner_exited", "runner_id": "runner_abc123"}')


def test_runner_status_frame_round_trip() -> None:
    """
    Verify HostRunnerStatusFrame survives encode → decode.

    A garbled runner_id here would make the host answer about the wrong
    runner, so the dispatch path could wait for (or relaunch) the wrong
    one.
    """
    original = HostRunnerStatusFrame(
        request_id="req_rs_1",
        runner_id="runner_token_abc",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostRunnerStatusFrame)
    assert decoded.request_id == "req_rs_1"
    assert decoded.runner_id == "runner_token_abc"


def test_runner_status_result_frame_round_trip() -> None:
    """
    Verify HostRunnerStatusResultFrame survives encode → decode for each
    verdict.

    ``status`` is the entire signal the dispatch gate acts on — a lossy
    round-trip would make the server wait when it should relaunch, or
    vice versa.
    """
    for status in ("alive", "dead", "unknown"):
        original = HostRunnerStatusResultFrame(
            request_id="req_rs_1",
            status=status,
        )
        decoded = decode_host_frame(encode_host_frame(original))
        assert isinstance(decoded, HostRunnerStatusResultFrame)
        assert decoded.request_id == "req_rs_1"
        assert decoded.status == status


def test_decode_unknown_kind_raises() -> None:
    """
    Verify that an unknown frame kind raises ValueError.

    The host tunnel must reject frames it doesn't understand
    rather than silently ignoring them.
    """
    with pytest.raises(ValueError, match="unknown host frame kind"):
        decode_host_frame('{"kind": "host.unknown_frame"}')


def test_decode_missing_kind_raises() -> None:
    """
    Verify that a frame without a ``kind`` field raises ValueError.

    A kindless frame is malformed — it must not parse as any frame
    type.
    """
    with pytest.raises(ValueError, match="missing 'kind' field"):
        decode_host_frame('{"version": "0.1.0"}')


def test_decode_missing_required_field_raises() -> None:
    """
    Verify that a frame missing a required field raises ValueError.

    If required fields aren't validated, a frame with missing data
    would create a dataclass with None where a str is expected,
    causing downstream crashes.
    """
    with pytest.raises(ValueError, match="missing required string field"):
        decode_host_frame('{"kind": "host.hello", "frame_protocol_version": 1, "name": "laptop"}')


def test_decode_invalid_json_raises() -> None:
    """
    Verify that malformed JSON raises ValueError.
    """
    with pytest.raises(ValueError, match="not valid JSON"):
        decode_host_frame("not json at all")


def test_encode_unknown_type_raises() -> None:
    """
    Verify that encoding an unknown frame type raises TypeError.
    """
    with pytest.raises(TypeError, match="unknown host frame type"):
        encode_host_frame("not a frame")  # type: ignore[arg-type]


# ── host.stat frames ────────────────────────────────────


def test_stat_frame_round_trip() -> None:
    """
    Verify HostStatFrame request frame survives encode → decode.

    Pins the wire shape that session-create validation relies on:
    a single ``path`` field that may be absolute or tilde-prefixed.
    If this field name or type drifts, the validation flow can't
    talk to the host.
    """
    original = HostStatFrame(request_id="req_stat_1", path="/Users/corey/universe")
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStatFrame)
    assert decoded.request_id == "req_stat_1"
    assert decoded.path == "/Users/corey/universe"


def test_stat_frame_accepts_tilde_path() -> None:
    """
    Verify HostStatFrame round-trips a tilde-prefixed path verbatim.

    The host (not the server) is the source of truth for ``~``
    expansion — see designs/SESSION_WORKSPACE_SELECTION.md. The
    frame must therefore preserve tildes through the wire so the
    host's stat handler can do the expansion. If the encoder
    silently expands tildes, server-side resolution would diverge
    from the host's process owner.
    """
    original = HostStatFrame(request_id="req_stat_tilde", path="~/projects")
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStatFrame)
    assert decoded.path == "~/projects"


def test_stat_result_directory_round_trip() -> None:
    """
    Verify HostStatResultFrame for an existing directory survives
    encode → decode.

    Three properties matter for the server-side validator:
    ``exists`` is True, ``type`` is ``"directory"``, and
    ``canonical_path`` carries the realpath. Validation step 4
    (workspace boundary check) operates on canonical_path; if
    that field is dropped, every host-launched session would be
    rejected as "outside boundary."
    """
    original = HostStatResultFrame(
        request_id="req_stat_2",
        status="ok",
        exists=True,
        type="directory",
        canonical_path="/Users/corey/universe",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStatResultFrame)
    assert decoded.request_id == "req_stat_2"
    assert decoded.status == "ok"
    assert decoded.exists is True
    assert decoded.type == "directory"
    assert decoded.canonical_path == "/Users/corey/universe"
    assert decoded.error is None


def test_stat_result_missing_path_round_trip() -> None:
    """
    Verify HostStatResultFrame for a non-existent path round-trips.

    When ``exists`` is False, ``type`` and ``canonical_path`` must
    both be None. If a stale ``canonical_path`` carried over (e.g.
    from the input path), the server might store a session row
    pointing at a phantom directory — exactly the orphan-session
    scenario session-create validation is meant to prevent.
    """
    original = HostStatResultFrame(
        request_id="req_stat_3",
        status="ok",
        exists=False,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStatResultFrame)
    assert decoded.exists is False
    assert decoded.type is None
    assert decoded.canonical_path is None
    assert decoded.error is None


def test_stat_result_failed_round_trip() -> None:
    """
    Verify HostStatResultFrame survives encode → decode for I/O failures.

    ``status: "failed"`` is reserved for unexpected errors (EIO,
    etc.). EACCES and ENOENT both fold into ``status: "ok",
    exists: false`` per the design. The error message must
    survive so the server can surface it.
    """
    original = HostStatResultFrame(
        request_id="req_stat_4",
        status="failed",
        exists=False,
        error="I/O error reading filesystem",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStatResultFrame)
    assert decoded.status == "failed"
    assert decoded.error == "I/O error reading filesystem"


def test_stat_result_missing_exists_field_raises() -> None:
    """
    Verify that decoding a stat_result without ``exists`` raises
    ValueError.

    ``exists`` is the load-bearing bit for validation. A frame
    that omits it would cause silent ``False`` defaulting and
    every legitimate path would fail validation. Decoding must
    fail loud instead.
    """
    with pytest.raises(ValueError, match="missing required bool field"):
        decode_host_frame('{"kind": "host.stat_result", "request_id": "r", "status": "ok"}')


def test_stat_request_missing_path_raises() -> None:
    """
    Verify that decoding a stat request without ``path`` raises
    ValueError.

    Without ``path`` the host has no way to know what to stat;
    a default-to-empty would silently stat the host process's cwd
    and return misleading data. Failing loud preserves safety.
    """
    with pytest.raises(ValueError, match="missing required string field"):
        decode_host_frame('{"kind": "host.stat", "request_id": "r"}')


# ── host.list_dir frames ────────────────────────────────


def test_list_dir_frame_round_trip() -> None:
    """
    Verify HostListDirFrame request frame survives encode → decode.

    Pins the wire shape used by the directory picker: ``path`` plus
    pagination fields (``limit`` / ``after`` / ``before``).
    """
    original = HostListDirFrame(
        request_id="req_list_1",
        path="/Users/corey/projects",
        limit=20,
        after=None,
        before=None,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListDirFrame)
    assert decoded.request_id == "req_list_1"
    assert decoded.path == "/Users/corey/projects"
    assert decoded.limit == 20
    assert decoded.after is None
    assert decoded.before is None


def test_list_dir_frame_with_pagination_cursors() -> None:
    """
    Verify pagination cursors round-trip.

    Without round-tripping, the Web UI's "next page" / "prev page"
    cursors would silently degrade (always returning the first page).
    """
    original = HostListDirFrame(
        request_id="req_list_2",
        path="/foo",
        limit=10,
        after="/foo/m",
        before=None,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListDirFrame)
    assert decoded.limit == 10
    assert decoded.after == "/foo/m"


def test_list_dir_frame_accepts_tilde_path() -> None:
    """
    Verify a tilde-prefixed path round-trips verbatim.

    The host (not the server) is the source of truth for ``~`` —
    same rules as host.stat. The frame must therefore preserve
    tildes through the wire so the host's list_dir handler can
    expand against its own process owner.
    """
    original = HostListDirFrame(request_id="req_list_tilde", path="~/projects")
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListDirFrame)
    assert decoded.path == "~/projects"


def test_list_dir_result_round_trip() -> None:
    """
    Verify HostListDirResultFrame survives encode → decode with
    multiple entry types.

    Each entry must carry name, absolute path, type, optional bytes,
    and modified_at. If any field is dropped or mis-typed, the Web
    UI's tree view would render with missing data.
    """
    original = HostListDirResultFrame(
        request_id="req_list_3",
        status="ok",
        entries=[
            HostListDirEntry(
                name="src",
                path="/Users/corey/foo/src",
                type="directory",
                bytes=None,
                modified_at=1779980000,
            ),
            HostListDirEntry(
                name="README.md",
                path="/Users/corey/foo/README.md",
                type="file",
                bytes=1234,
                modified_at=1779980100,
            ),
        ],
        has_more=False,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListDirResultFrame)
    assert decoded.status == "ok"
    assert decoded.has_more is False
    assert len(decoded.entries) == 2
    assert decoded.entries[0].type == "directory"
    assert decoded.entries[0].bytes is None
    assert decoded.entries[1].type == "file"
    assert decoded.entries[1].bytes == 1234


def test_list_dir_result_empty_entries_round_trip() -> None:
    """
    Verify a result with an empty entry list round-trips.

    Empty directories are common (a fresh project, a checkout
    clean state). If the encoder drops empty arrays, the Web UI
    would crash trying to iterate ``None``.
    """
    original = HostListDirResultFrame(
        request_id="req_list_empty",
        status="ok",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListDirResultFrame)
    assert decoded.entries == []
    assert decoded.has_more is False


def test_list_dir_result_failed_round_trip() -> None:
    """
    Verify a failure status survives encode → decode with the error
    message intact.

    Without the error message, the route layer can't surface
    ``"path does not exist"`` etc. to the user — it would have to
    fall back to a generic 500.
    """
    original = HostListDirResultFrame(
        request_id="req_list_fail",
        status="failed",
        error="scandir failed: I/O error",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListDirResultFrame)
    assert decoded.status == "failed"
    assert decoded.error == "scandir failed: I/O error"
    assert decoded.entries == []


def test_list_dir_request_missing_path_raises() -> None:
    """
    Verify decoding a list_dir without ``path`` raises ValueError.

    Without ``path`` the host has nothing to list; a default-to-cwd
    fallback would silently stat the host process's working dir
    and return misleading data. Fail loud instead.
    """
    with pytest.raises(ValueError, match="missing required string field"):
        decode_host_frame('{"kind": "host.list_dir", "request_id": "r"}')


def test_list_dir_result_entry_missing_modified_at_raises() -> None:
    """
    Verify each entry must have a ``modified_at`` integer.

    The Web UI sorts entries by mtime; a missing field would make
    the sort silently inconsistent across pages.
    """
    bad = (
        '{"kind": "host.list_dir_result", "request_id": "r", "status": "ok", '
        '"entries": [{"name": "x", "path": "/x", "type": "file", "bytes": 1}], '
        '"has_more": false}'
    )
    with pytest.raises(ValueError, match="modified_at"):
        decode_host_frame(bad)


def test_create_worktree_frame_round_trip() -> None:
    """Verify HostCreateWorktreeFrame survives encode → decode.

    A garbled repo_path or branch_name would create the worktree in
    the wrong place or with the wrong branch; a lost timeout_s would cut
    a large checkout short.
    """
    original = HostCreateWorktreeFrame(
        request_id="req_wt_1",
        repo_path="/Users/alice/myrepo",
        branch_name="feature/login",
        base_branch="main",
        timeout_s=3600.0,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateWorktreeFrame)
    assert decoded == original


def test_create_worktree_frame_optional_base_defaults_none() -> None:
    """Verify base_branch is nullable and round-trips as None."""
    original = HostCreateWorktreeFrame(
        request_id="req_wt_2",
        repo_path="/repo",
        branch_name="wip",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateWorktreeFrame)
    assert decoded.base_branch is None


def test_create_worktree_frame_existing_branch_round_trip() -> None:
    """Verify existing_branch=True survives encode → decode.

    A dropped flag would make the host try to CREATE the branch (with
    ``-b``), which fails because it already exists — the deleted-worktree
    recreate would break.
    """
    original = HostCreateWorktreeFrame(
        request_id="req_wt_3",
        repo_path="/repo",
        branch_name="fix-1",
        existing_branch=True,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateWorktreeFrame)
    assert decoded.existing_branch is True
    assert decoded == original


def test_create_worktree_frame_existing_branch_absent_defaults_false() -> None:
    """A frame from an older server (no existing_branch key) decodes as False."""
    import json

    encoded = encode_host_frame(
        HostCreateWorktreeFrame(request_id="req_wt_4", repo_path="/repo", branch_name="wip")
    )
    msg = json.loads(encoded)
    msg.pop("existing_branch", None)
    decoded = decode_host_frame(json.dumps(msg))
    assert isinstance(decoded, HostCreateWorktreeFrame)
    assert decoded.existing_branch is False


def test_create_worktree_frame_timeout_absent_defaults_none() -> None:
    """A frame from an older server, without ``timeout_s``, decodes as ``None``."""
    import json

    encoded = encode_host_frame(
        HostCreateWorktreeFrame(request_id="req_wt_6", repo_path="/repo", branch_name="wip")
    )
    msg = json.loads(encoded)
    msg.pop("timeout_s")
    decoded = decode_host_frame(json.dumps(msg))
    assert isinstance(decoded, HostCreateWorktreeFrame)
    assert decoded.timeout_s is None


@pytest.mark.parametrize(
    "raw_timeout",
    ["0", "true", '"60"', "Infinity", "NaN", "1" + "0" * 400],
    ids=["zero", "bool", "string", "infinity", "nan", "overflow"],
)
def test_create_worktree_frame_timeout_rejects_unusable_values(raw_timeout: str) -> None:
    """A budget the host cannot wait on is a malformed frame, not silently kept."""
    encoded = encode_host_frame(
        HostCreateWorktreeFrame(request_id="req_wt_7", repo_path="/repo", branch_name="wip")
    )
    with pytest.raises(ValueError, match="timeout_s"):
        decode_host_frame(encoded.replace('"timeout_s": null', f'"timeout_s": {raw_timeout}'))


def test_create_worktree_result_frame_round_trip() -> None:
    """Verify HostCreateWorktreeResultFrame survives encode → decode.

    Preserve the worktree root and the selected session subdirectory separately.
    """
    original = HostCreateWorktreeResultFrame(
        request_id="req_wt_1",
        status="ok",
        worktree_path="/Users/alice/myrepo-worktrees/feature-login",
        branch="feature/login",
        workspace="/Users/alice/myrepo-worktrees/feature-login/web",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateWorktreeResultFrame)
    assert decoded == original


def test_create_worktree_result_frame_failure_round_trip() -> None:
    """Verify a failed create-worktree result carries its error."""
    original = HostCreateWorktreeResultFrame(
        request_id="req_wt_1",
        status="failed",
        error="branch 'x' already exists",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateWorktreeResultFrame)
    assert decoded.worktree_path is None
    assert decoded.error == "branch 'x' already exists"


def test_remove_worktree_frame_round_trip() -> None:
    """Verify HostRemoveWorktreeFrame survives encode → decode.

    A dropped delete_branch flag would silently change cleanup
    behavior (delete the branch when the user didn't ask, or vice
    versa).
    """
    original = HostRemoveWorktreeFrame(
        request_id="req_rm_1",
        worktree_path="/Users/alice/myrepo-worktrees/feature-login",
        branch="feature/login",
        delete_branch=True,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostRemoveWorktreeFrame)
    assert decoded == original


def test_remove_worktree_frame_non_bool_delete_branch_raises() -> None:
    """Verify a non-bool delete_branch is rejected, not coerced.

    Coercing a truthy string to True would delete a branch the user
    didn't ask to delete.
    """
    bad = (
        '{"kind": "host.remove_worktree", "request_id": "r", '
        '"worktree_path": "/x", "delete_branch": "yes"}'
    )
    with pytest.raises(ValueError, match="delete_branch"):
        decode_host_frame(bad)


def test_remove_worktree_result_frame_round_trip() -> None:
    """Verify HostRemoveWorktreeResultFrame survives encode → decode."""
    original = HostRemoveWorktreeResultFrame(request_id="req_rm_1", status="ok")
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostRemoveWorktreeResultFrame)
    assert decoded == original


# ── host.list_worktrees frames ──────────────────────────


@pytest.mark.parametrize("for_cleanup", [True, False])
def test_list_worktrees_frame_round_trip(for_cleanup: bool) -> None:
    """Verify HostListWorktreesFrame survives encode → decode.

    A garbled repo_path would list the wrong repository's worktrees.
    """
    original = HostListWorktreesFrame(
        request_id="req_wt_ls_1",
        repo_path="/Users/alice/myrepo",
        for_cleanup=for_cleanup,
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListWorktreesFrame)
    assert decoded == original


@pytest.mark.parametrize("legacy_provider", [False, True])
def test_list_worktrees_result_frame_round_trip(legacy_provider: bool) -> None:
    """Verify HostListWorktreesResultFrame survives encode → decode.

    The worktree dicts feed the picker; a dropped or reshaped field
    would break branch prefill / start-in-worktree selection.
    """
    original = HostListWorktreesResultFrame(
        request_id="req_wt_ls_1",
        status="ok",
        worktrees=[
            {
                "path": "/Users/alice/myrepo",
                "branch": "main",
                "is_main": True,
                "detached": False,
                **({"remote_provider": "github"} if legacy_provider else {}),
                "updated_at": 1_700_000_000,
            },
            {
                "path": "/Users/alice/myrepo-worktrees/feature-login",
                "branch": "feature/login",
                "is_main": False,
                "detached": False,
            },
        ],
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListWorktreesResultFrame)
    assert decoded == original


def test_list_worktrees_result_frame_accepts_legacy_entries_without_metadata() -> None:
    """Older hosts may omit optional metadata without breaking decoding."""
    decoded = decode_host_frame(
        '{"kind":"host.list_worktrees_result","request_id":"r","status":"ok",'
        '"worktrees":[{"path":"/repo","branch":"main","is_main":true,'
        '"detached":false}],"error":null}'
    )
    assert isinstance(decoded, HostListWorktreesResultFrame)
    assert decoded.worktrees == [
        {"path": "/repo", "branch": "main", "is_main": True, "detached": False}
    ]


def test_list_worktrees_result_frame_failure_round_trip() -> None:
    """Verify a failed list-worktrees result carries its error and null list."""
    original = HostListWorktreesResultFrame(
        request_id="req_wt_ls_1",
        status="failed",
        error="not a git repository",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostListWorktreesResultFrame)
    assert decoded.worktrees is None
    assert decoded.error == "not a git repository"


def test_list_worktrees_result_frame_rejects_non_list() -> None:
    """A non-list ``worktrees`` field is rejected, not coerced."""
    bad = (
        '{"kind": "host.list_worktrees_result", "request_id": "r", '
        '"status": "ok", "worktrees": "nope"}'
    )
    with pytest.raises(ValueError, match="worktrees"):
        decode_host_frame(bad)


# ── host.clone_repository frames ────────────────────────


def test_clone_repository_frame_round_trip() -> None:
    """Request frames keep the URL, destination and optional branch verbatim."""
    original = HostCloneRepositoryFrame(
        request_id="req_clone_1",
        url="https://git.example.com/team/app.git",
        path="~/code/app",
        branch="release",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCloneRepositoryFrame)
    assert decoded == original


def test_clone_repository_frame_defaults_branch_to_none() -> None:
    """A request without a branch decodes to the remote default (``None``)."""
    decoded = decode_host_frame(
        '{"kind": "host.clone_repository", "request_id": "r", '
        '"url": "https://git.example.com/team/app.git", "path": "/tmp/app"}'
    )
    assert isinstance(decoded, HostCloneRepositoryFrame)
    assert decoded.branch is None


def test_clone_repository_result_round_trip_keeps_error_code() -> None:
    """The error class survives the wire so the route can pick the HTTP status."""
    original = HostCloneRepositoryResultFrame(
        request_id="req_clone_2",
        status="failed",
        error="The clone took too long and was stopped",
        error_code="clone_timeout",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCloneRepositoryResultFrame)
    assert decoded == original


def test_clone_repository_result_success_round_trip() -> None:
    """A successful result carries the checkout path and no error."""
    original = HostCloneRepositoryResultFrame(
        request_id="req_clone_3", status="ok", path="/home/alice/code/app"
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCloneRepositoryResultFrame)
    assert decoded == original


# ── host.create_dir frames ──────────────────────────────


def test_create_dir_frame_round_trip() -> None:
    """
    Verify HostCreateDirFrame request frame survives encode → decode.

    Pins the wire shape used by the picker's "New folder" action:
    ``request_id`` plus the directory ``path`` to create.
    """
    original = HostCreateDirFrame(
        request_id="req_mkdir_1",
        path="/Users/corey/projects/new-app",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateDirFrame)
    assert decoded == original


def test_create_dir_frame_accepts_tilde_path() -> None:
    """
    Verify a tilde-prefixed path round-trips verbatim.

    The host (not the server) expands ``~``, same rules as
    ``host.list_dir`` — so the tilde must survive the wire.
    """
    original = HostCreateDirFrame(request_id="req_mkdir_tilde", path="~/scratch")
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateDirFrame)
    assert decoded.path == "~/scratch"


def test_create_dir_request_missing_path_raises() -> None:
    """
    Verify decoding a create_dir without ``path`` raises ValueError.

    Without ``path`` the host has nothing to create; failing loud
    beats silently creating something under the process cwd.
    """
    with pytest.raises(ValueError, match="missing required string field"):
        decode_host_frame('{"kind": "host.create_dir", "request_id": "r"}')


def test_create_dir_result_success_round_trip() -> None:
    """
    Verify a successful create-dir result round-trips with the created
    absolute path intact.

    The picker navigates into ``path`` after creating it; a dropped
    field would leave the user staring at the old directory.
    """
    original = HostCreateDirResultFrame(
        request_id="req_mkdir_2",
        status="ok",
        path="/Users/corey/projects/new-app",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateDirResultFrame)
    assert decoded == original


def test_create_dir_result_error_round_trip() -> None:
    """
    Verify an expected filesystem error round-trips with the message
    intact and ``path`` left ``None``.

    The route maps a non-empty ``error`` to a 409 so the picker can
    show "directory already exists" — that hinges on the message
    surviving the wire.
    """
    original = HostCreateDirResultFrame(
        request_id="req_mkdir_3",
        status="ok",
        error="directory already exists",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostCreateDirResultFrame)
    assert decoded.status == "ok"
    assert decoded.path is None
    assert decoded.error == "directory already exists"


def test_install_harness_frame_round_trip() -> None:
    """
    Verify HostInstallHarnessFrame survives encode → decode.

    The host maps ``harness`` to an install-spec key; a garbled value
    would install (or reject) the wrong harness.
    """
    original = HostInstallHarnessFrame(
        request_id="req_install_1",
        harness="claude",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostInstallHarnessFrame)
    assert decoded.request_id == "req_install_1"
    assert decoded.harness == "claude"


def test_install_harness_result_success_round_trip() -> None:
    """
    Verify a successful install result round-trips with the refreshed
    readiness map intact.

    The server flips the UI badge off this map, so a dropped or garbled
    ``configured_harnesses`` would leave a stale "binary missing" badge
    after a successful install. The map mixes bool and string values
    (``"needs-auth"`` for an installed-but-unauthed harness), so both
    must survive the wire.
    """
    original = HostInstallHarnessResultFrame(
        request_id="req_install_2",
        status="ok",
        configured_harnesses={"claude-native": True, "codex-native": "needs-auth"},
        version="2.1.295",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostInstallHarnessResultFrame)
    assert decoded.status == "ok"
    assert decoded.configured_harnesses == {
        "claude-native": True,
        "codex-native": "needs-auth",
    }
    assert decoded.version == "2.1.295"
    assert decoded.error is None


def test_install_harness_result_failure_round_trip() -> None:
    """
    Verify a failed install round-trips the reason and leaves the
    readiness map ``None``.

    The dialog surfaces ``error`` inline so the user sees why the
    install failed; when the installer never ran there is no fresh
    readiness to report, so the server keeps its prior view.
    """
    original = HostInstallHarnessResultFrame(
        request_id="req_install_3",
        status="failed",
        error="npm not found",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostInstallHarnessResultFrame)
    assert decoded.status == "failed"
    assert decoded.configured_harnesses is None
    assert decoded.version is None
    assert decoded.gateway_inference is None
    assert decoded.error == "npm not found"


def test_refresh_harnesses_frames_round_trip() -> None:
    request = decode_host_frame(
        encode_host_frame(HostRefreshHarnessesFrame(request_id="refresh-1"))
    )
    assert isinstance(request, HostRefreshHarnessesFrame)
    assert request.request_id == "refresh-1"

    result = decode_host_frame(
        encode_host_frame(
            HostRefreshHarnessesResultFrame(
                request_id="refresh-1",
                status="ok",
                configured_harnesses={"codex-native": True},
                gateway_inference={"codex-native": False},
            )
        )
    )
    assert isinstance(result, HostRefreshHarnessesResultFrame)
    assert result.configured_harnesses == {"codex-native": True}
    assert result.gateway_inference == {"codex-native": False}


def test_probe_harness_accounts_frames_round_trip() -> None:
    request = decode_host_frame(
        encode_host_frame(HostProbeAccountsFrame(request_id="accounts-1", refresh_codex=True))
    )
    assert request == HostProbeAccountsFrame(request_id="accounts-1", refresh_codex=True)

    result = decode_host_frame(
        encode_host_frame(
            HostProbeAccountsResultFrame(
                request_id="accounts-1",
                status="ok",
                harness_accounts={"codex": {"kind": "chatgpt"}},
            )
        )
    )
    assert result == HostProbeAccountsResultFrame(
        request_id="accounts-1",
        status="ok",
        harness_accounts={"codex": {"kind": "chatgpt"}},
    )


def test_result_frames_round_trip_gateway_inference() -> None:
    install = HostInstallHarnessResultFrame(
        request_id="req_install_4",
        status="ok",
        configured_harnesses={"claude-native": True},
        gateway_inference={"claude-native": False},
    )
    decoded_install = decode_host_frame(encode_host_frame(install))
    assert isinstance(decoded_install, HostInstallHarnessResultFrame)
    assert decoded_install.gateway_inference == {"claude-native": False}

    secret = HostStoreSecretResultFrame(
        request_id="req_cred_2",
        status="ok",
        configured_harnesses={"codex": True},
        gateway_inference={"codex": True},
    )
    decoded_secret = decode_host_frame(encode_host_frame(secret))
    assert isinstance(decoded_secret, HostStoreSecretResultFrame)
    assert decoded_secret.gateway_inference == {"codex": True}


def test_store_secret_key_frame_round_trip() -> None:
    """A key store-secret request survives encode → decode with the secret.

    The ``kind`` field rides on the wire as ``kind_`` to avoid colliding with
    the frame-type ``kind`` discriminator; a decode that read the wrong key
    would lose the credential kind. The secret must round-trip so the host can
    write it.
    """
    original = HostStoreSecretFrame(
        request_id="req_cred_1",
        harness="claude",
        kind="key",
        secret_value="sk-ant-SECRET",
        default_model="claude-sonnet-4-6",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostStoreSecretFrame)
    assert decoded.request_id == "req_cred_1"
    assert decoded.harness == "claude"
    assert decoded.kind == "key"
    assert decoded.secret_value == "sk-ant-SECRET"
    assert decoded.default_model == "claude-sonnet-4-6"


def test_store_secret_gateway_and_adopt_round_trip() -> None:
    """Gateway (base_url + wire_api) and adopt (env_var, no secret) round-trip."""
    gateway = HostStoreSecretFrame(
        request_id="req_cred_2",
        harness="codex",
        kind="gateway",
        secret_value="gw-TOKEN",
        base_url="https://openrouter.ai/api/v1",
        wire_api="chat",
    )
    decoded_gw = decode_host_frame(encode_host_frame(gateway))
    assert isinstance(decoded_gw, HostStoreSecretFrame)
    assert decoded_gw.kind == "gateway"
    assert decoded_gw.base_url == "https://openrouter.ai/api/v1"
    assert decoded_gw.wire_api == "chat"

    adopt = HostStoreSecretFrame(
        request_id="req_cred_3",
        harness="codex",
        kind="adopt",
        env_var="OPENAI_API_KEY",
    )
    decoded_adopt = decode_host_frame(encode_host_frame(adopt))
    assert isinstance(decoded_adopt, HostStoreSecretFrame)
    assert decoded_adopt.kind == "adopt"
    assert decoded_adopt.env_var == "OPENAI_API_KEY"
    assert decoded_adopt.secret_value is None


def test_store_secret_value_is_redacted_from_telemetry() -> None:
    """The ``secret_value`` field is masked by the telemetry redactor.

    The frame body is recorded on a span when content capture is on; the field
    is named so ``_REDACT_KEY_SUBSTRINGS`` masks it. A rename that broke this
    would leak the credential onto a trace.
    """
    from omnigent.runtime import telemetry

    redacted = telemetry._redact_payload(
        {"secret_value": "sk-ant-SECRET", "harness": "claude", "kind_": "key"}
    )
    assert redacted["secret_value"] == "[redacted]"
    assert redacted["harness"] == "claude"


def test_store_secret_result_round_trip() -> None:
    """The result frame round-trips status + refreshed readiness (never a secret)."""
    ok = HostStoreSecretResultFrame(
        request_id="req_cred_1",
        status="ok",
        configured_harnesses={"claude-native": True},
    )
    decoded = decode_host_frame(encode_host_frame(ok))
    assert isinstance(decoded, HostStoreSecretResultFrame)
    assert decoded.status == "ok"
    assert decoded.configured_harnesses == {"claude-native": True}

    failed = HostStoreSecretResultFrame(
        request_id="req_cred_1",
        status="failed",
        error="a gateway requires a base_url",
    )
    decoded_f = decode_host_frame(encode_host_frame(failed))
    assert isinstance(decoded_f, HostStoreSecretResultFrame)
    assert decoded_f.status == "failed"
    assert decoded_f.error == "a gateway requires a base_url"
    assert decoded_f.configured_harnesses is None


def test_detect_credentials_round_trip() -> None:
    """The detect request + result round-trip; the result carries only descriptors."""
    req = HostDetectCredentialsFrame(request_id="req_detect_1")
    decoded_req = decode_host_frame(encode_host_frame(req))
    assert isinstance(decoded_req, HostDetectCredentialsFrame)
    assert decoded_req.request_id == "req_detect_1"

    result = HostDetectCredentialsResultFrame(
        request_id="req_detect_1",
        credentials=[
            {"family": "anthropic", "source": "$ANTHROPIC_API_KEY", "env_var": "ANTHROPIC_API_KEY"}
        ],
    )
    decoded = decode_host_frame(encode_host_frame(result))
    assert isinstance(decoded, HostDetectCredentialsResultFrame)
    assert decoded.credentials == [
        {"family": "anthropic", "source": "$ANTHROPIC_API_KEY", "env_var": "ANTHROPIC_API_KEY"}
    ]


def test_detect_credentials_result_drops_malformed_entries() -> None:
    """A garbled credentials payload keeps only well-formed string entries."""
    encoded = json.dumps(
        {
            "kind": "host.detect_credentials_result",
            "request_id": "r1",
            "credentials": [
                {"family": "anthropic", "source": "$X", "env_var": "X"},  # kept
                {"family": 123, "source": "$Y"},  # dropped (non-str family)
                "not-a-dict",  # dropped
                {"source": "$Z"},  # dropped (no family)
            ],
        }
    )
    decoded = decode_host_frame(encoded)
    assert isinstance(decoded, HostDetectCredentialsResultFrame)
    assert decoded.credentials == [{"family": "anthropic", "source": "$X", "env_var": "X"}]


def test_fs_request_round_trip() -> None:
    """
    Verify an fs request round-trips with op, workspace, session, and params.

    The host reads a session's workspace from disk to serve the file panel
    when the runner is offline; a dropped ``params`` would silently read the
    root / default page instead of what the client asked for.
    """
    original = HostFsRequestFrame(
        request_id="req_fs_1",
        op="list_or_read",
        workspace="/Users/corey/project",
        session_id="conv_abc123",
        params={"path": "src", "limit": 100, "order": "asc"},
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostFsRequestFrame)
    assert decoded == original


def test_fs_request_defaults_empty_params() -> None:
    """
    Verify an fs request with no ``params`` decodes to an empty dict.

    The ``changes`` op carries no params; it must not fail to decode nor
    surface ``None`` where the handler expects a dict.
    """
    decoded = decode_host_frame(
        '{"kind": "host.fs_request", "request_id": "r", "op": "changes", '
        '"workspace": "/w", "session_id": "s"}'
    )
    assert isinstance(decoded, HostFsRequestFrame)
    assert decoded.params == {}


def test_fs_request_missing_op_raises() -> None:
    """
    Verify decoding an fs request without ``op`` raises ValueError.

    Without an op the host cannot route the read; failing loud beats
    guessing an operation.
    """
    with pytest.raises(ValueError, match="missing required string field"):
        decode_host_frame(
            '{"kind": "host.fs_request", "request_id": "r", "workspace": "/w", "session_id": "s"}'
        )


def test_fs_request_non_object_params_raises() -> None:
    """
    Verify a non-object ``params`` is rejected rather than silently dropped.

    A malformed peer sending ``params: []`` should fail decode instead of
    reaching the handler as the wrong type.
    """
    with pytest.raises(ValueError, match="must be a JSON object: 'params'"):
        decode_host_frame(
            '{"kind": "host.fs_request", "request_id": "r", "op": "changes", '
            '"workspace": "/w", "session_id": "s", "params": []}'
        )


def test_fs_write_round_trip() -> None:
    """A host.fs_write_request round-trips op, workspace, session, and params.

    The write frame carries the GitHub preference selection to the host when the
    runner is offline; a dropped ``params`` would apply an empty selection.
    """
    original = HostFsWriteFrame(
        request_id="req_fsw_1",
        op="github_set_preference",
        workspace="/Users/corey/project",
        session_id="conv_abc123",
        params={"account": "octocat", "remote": "origin"},
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostFsWriteFrame)
    assert decoded == original


def test_fs_write_non_object_params_raises() -> None:
    """A non-object ``params`` on a write frame is rejected, like the read frame."""
    with pytest.raises(ValueError, match="must be a JSON object: 'params'"):
        decode_host_frame(
            '{"kind": "host.fs_write_request", "request_id": "r", '
            '"op": "github_set_preference", "workspace": "/w", "session_id": "s", '
            '"params": []}'
        )


def test_fs_result_success_round_trip() -> None:
    """
    Verify a successful fs result round-trips with the payload intact.

    The payload is the runner-shaped JSON the panel renders; a dropped
    field would blank the viewer even though the host read succeeded.
    """
    original = HostFsResultFrame(
        request_id="req_fs_2",
        status="ok",
        payload={"object": "list", "data": [], "has_more": False},
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostFsResultFrame)
    assert decoded == original


def test_fs_result_error_round_trip() -> None:
    """
    Verify an fs error result round-trips with the status/code/message.

    The server reproduces the runner's HTTP response from these fields; a
    404 that arrived as a 500 would mislead the client's error handling.
    """
    original = HostFsResultFrame(
        request_id="req_fs_3",
        status="error",
        error_status=404,
        error_code="not_found",
        error="Path 'missing.py' not found",
    )
    decoded = decode_host_frame(encode_host_frame(original))
    assert isinstance(decoded, HostFsResultFrame)
    assert decoded == original


def test_fs_result_null_payload_round_trip() -> None:
    """
    Verify an fs result with a null payload decodes cleanly.

    Error results carry no payload; ``null`` must not be coerced into a
    dict nor raise during decode.
    """
    decoded = decode_host_frame(
        '{"kind": "host.fs_result", "request_id": "r", "status": "error", '
        '"payload": null, "error_status": 500, "error_code": "boom", "error": "x"}'
    )
    assert isinstance(decoded, HostFsResultFrame)
    assert decoded.payload is None
    assert decoded.error_status == 500


@pytest.mark.parametrize(
    ("error_code", "error", "expected"),
    [
        (HARNESS_NOT_CONFIGURED_ERROR_CODE, "any text", HARNESS_NOT_CONFIGURED_ERROR_CODE),
        (WORKSPACE_MISSING_ERROR_CODE, "any text", WORKSPACE_MISSING_ERROR_CODE),
        # Rolling upgrade: an older host sends the reason with no code.
        (None, "workspace path does not exist: /w", WORKSPACE_MISSING_ERROR_CODE),
        # Uncategorized failures stay generic, however they are worded.
        (None, "workspace path does not exist: /elsewhere", None),
        (None, "runner exited with code 1", None),
        (None, None, None),
        ("some_future_code", "any text", None),
        # A launch-handler fault is a generic failure: the server cannot
        # describe its cause, so the host's text must not be surfaced.
        (LAUNCH_HANDLER_FAILED_ERROR_CODE, "host failed to handle the launch request: x", None),
    ],
)
def test_classify_launch_refusal(
    error_code: str | None, error: str | None, expected: str | None
) -> None:
    """Only the two categorical refusals classify; everything else is generic."""
    assert classify_launch_refusal(error_code, error, "/w") == expected


def test_workspace_missing_message_is_the_host_spelling() -> None:
    """Producer and consumer share one spelling so the compat match holds."""
    assert workspace_missing_message("/w") == "workspace path does not exist: /w"
    assert classify_launch_refusal(None, workspace_missing_message("/w"), "/w") == (
        WORKSPACE_MISSING_ERROR_CODE
    )


def test_list_worktrees_legacy_request_defaults_to_picker_mode() -> None:
    """Old servers do not send the cleanup-only recovery flag."""
    frame = decode_host_frame(
        '{"kind":"host.list_worktrees","request_id":"old", "repo_path":"/repo"}'
    )
    assert isinstance(frame, HostListWorktreesFrame)
    assert frame.for_cleanup is False


@pytest.mark.parametrize(
    "frame",
    [
        HostPluginsFrame("p"),
        HostPluginsResultFrame("p", "ok", plugins=[{"name": "tool"}]),
        HostPluginsResultFrame("p", "failed", error="failed"),
    ],
)
def test_plugins_frames_round_trip(frame) -> None:
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_plugins_result_allow_list_and_malformed_payload() -> None:
    frame = decode_host_frame(
        json.dumps(
            {
                "kind": "host.plugins_result",
                "request_id": "p",
                "status": "ok",
                "plugins": [
                    {
                        "name": "tool",
                        "skill_entries": [{"id": "a" * 64, "name": "lint", "path": "/private"}],
                        "mcp_entries": [{"id": "b" * 64, "name": "docs", "env": "secret"}],
                        "env": {"TOKEN": "secret"},
                        "installPath": "/private",
                        "commands": "secret",
                    }
                ],
            }
        )
    )
    assert isinstance(frame, HostPluginsResultFrame)
    assert frame.plugins == [
        {
            "name": "tool",
            "skill_entries": [{"id": "a" * 64, "name": "lint"}],
            "mcp_entries": [{"id": "b" * 64, "name": "docs"}],
        }
    ]
    malformed = decode_host_frame(
        json.dumps(
            {"kind": "host.plugins_result", "request_id": "p", "status": "ok", "plugins": "secret"}
        )
    )
    assert isinstance(malformed, HostPluginsResultFrame)
    assert malformed.plugins is None


@pytest.mark.parametrize(
    "frame",
    [
        HostSkillContentFrame("s", "claude-native", "plugin:skill"),
        HostSkillContentFrame("s", "claude-native", "plugin:skill", "a" * 64),
        HostSkillContentResultFrame(
            "s", "ok", {"name": "skill", "description": "", "content": "body", "truncated": False}
        ),
        HostSkillContentResultFrame("s", "failed"),
    ],
)
def test_skill_content_round_trip(frame):
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_skill_content_allow_list_and_correlated_malformed_result():
    payload = {
        "kind": "host.skill_content_result",
        "request_id": "s",
        "status": "ok",
        "skill": {
            "name": "skill",
            "description": "",
            "content": "body",
            "truncated": False,
            "skill_dir": "/private",
            "files": "secret",
        },
        "error": "private",
    }
    frame = decode_host_frame(json.dumps(payload))
    assert isinstance(frame, HostSkillContentResultFrame)
    assert frame.skill == {
        "name": "skill",
        "description": "",
        "content": "body",
        "truncated": False,
    }
    assert frame.error == "private"
    payload["skill"]["truncated"] = "yes"
    frame = decode_host_frame(json.dumps(payload))
    assert isinstance(frame, HostSkillContentResultFrame)
    assert (frame.request_id, frame.status, frame.skill) == ("s", "failed", None)


@pytest.mark.parametrize(
    "frame",
    [
        HostMcpToolsFrame("m", "claude", "odd/server", "toolkit"),
        HostMcpToolsFrame("m", "claude", "odd/server", "toolkit", "a" * 64),
        HostMcpToolsResultFrame(
            "m", "ok", tools=[{"name": "read", "description": None}], connection="connected"
        ),
        HostMcpToolsResultFrame("m", "failed"),
    ],
)
def test_mcp_tools_round_trip(frame):
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_mcp_tools_allow_list_and_correlated_malformed_result():
    payload = {
        "kind": "host.mcp_tools_result",
        "request_id": "m",
        "status": "ok",
        "tools": [{"name": "read", "description": None, "inputSchema": {"secret": "value"}}],
        "connection": "connected",
        "truncated": False,
        "env": {"TOKEN": "secret"},
        "error": "private",
    }
    frame = decode_host_frame(json.dumps(payload))
    assert isinstance(frame, HostMcpToolsResultFrame)
    assert frame.tools == [{"name": "read", "description": None}]
    assert frame.error == "private"
    payload["tools"] = "private"
    frame = decode_host_frame(json.dumps(payload))
    assert isinstance(frame, HostMcpToolsResultFrame)
    assert (frame.request_id, frame.status, frame.tools) == ("m", "failed", [])


def test_import_local_session_archived_flag_defaults_and_must_be_a_bool() -> None:
    """``archived`` defaults to False from older hosts and must be a bool.

    The oversized-session chunk test covers its round trip.
    """
    legacy_session = {
        "external_session_id": "s1",
        "workspace": None,
        "items": [],
        "source": "codex",
    }
    legacy = decode_host_frame(
        json.dumps(
            {
                "kind": "host.import_local_session",
                "request_id": "req_imp",
                "total": 1,
                "session": legacy_session,
            }
        )
    )
    assert isinstance(legacy, HostImportLocalSessionFrame)
    assert legacy.session.archived is False

    with pytest.raises(ValueError, match="archived"):
        decode_host_frame(
            json.dumps(
                {
                    "kind": "host.import_local_session",
                    "request_id": "req_imp",
                    "total": 1,
                    "session": {**legacy_session, "archived": "yes"},
                }
            )
        )


def test_legacy_runner_exit_has_unknown_connection_history() -> None:
    """An old host's exit report remains valid without connection evidence."""
    frame = decode_host_frame(
        '{"kind":"host.runner_exited","runner_id":"runner_old","error":"exited"}'
    )
    assert isinstance(frame, HostRunnerExitedFrame)
    assert frame.had_connected is None


@pytest.mark.parametrize("invalid", ["true", "false", 0, 1, [], {}])
def test_runner_exit_rejects_non_boolean_connection_evidence(invalid: object) -> None:
    """Malformed evidence cannot turn a failed launch into a harmless idle exit."""
    with pytest.raises(ValueError, match="required bool field"):
        decode_host_frame(
            json.dumps(
                {
                    "kind": "host.runner_exited",
                    "runner_id": "runner_bad",
                    "error": "exited",
                    "had_connected": invalid,
                }
            )
        )


@pytest.mark.parametrize("activation", [None, [], ["claude"], ["claude", "codex"]])
def test_mcp_launch_activation_round_trip(activation):
    frame = HostLaunchRunnerFrame(
        "request", "token", "/repo", mcp_disabled_servers_active_harnesses=activation
    )
    wire = encode_host_frame(frame)
    assert decode_host_frame(wire) == frame
    assert ("mcp_disabled_servers_active_harnesses" in json.loads(wire)) is (
        activation is not None
    )


def test_enablement_fields_survive_inventory_allow_list():
    frame = HostMcpServersResultFrame(
        "request",
        "ok",
        mcp_servers=[
            {
                "name": "docs",
                "harness": "claude",
                "transport": "stdio",
                "scope": "user",
                "enabled": "false",
                "locked": "true",
                "command": "private",
            }
        ],
    )
    decoded = decode_host_frame(encode_host_frame(frame))
    assert decoded.mcp_servers[0]["enabled"] == "false"
    assert decoded.mcp_servers[0]["locked"] == "true"
    assert "command" not in decoded.mcp_servers[0]


def test_workspace_call_and_reply_frames_round_trip_bytes() -> None:
    """Request and response messages are raw protobuf bytes; base64 must carry them intact."""
    from omnigent.host.frames import HostWorkspaceCallFrame, HostWorkspaceReplyFrame

    call = HostWorkspaceCallFrame("req1", "~/project", "ReadFile", b"\x00\xff\n")
    reply = HostWorkspaceReplyFrame("req1", message=b"\x00\xff\n")
    end = HostWorkspaceReplyFrame("req1", done=True, error_code="not_found", error_message="gone")

    assert decode_host_frame(encode_host_frame(call)) == call
    assert decode_host_frame(encode_host_frame(reply)) == reply
    assert decode_host_frame(encode_host_frame(end)) == end


def test_a_pull_request_call_carries_its_session_and_the_servers_vouch() -> None:
    from omnigent.host.frames import HostWorkspaceCallFrame, PullRequestVouch

    vouch = PullRequestVouch(server_tracked=True, default_pr_url="https://example.com/a/b/pull/7")
    call = HostWorkspaceCallFrame("req1", "~/project", "GetPullRequest", b"", "conv_1", vouch)
    assert decode_host_frame(encode_host_frame(call)) == call
    # A call without them encodes as before, so an older host reads it unchanged.
    plain = json.loads(encode_host_frame(HostWorkspaceCallFrame("req1", "~/p", "ReadFile")))
    assert "session_id" not in plain and "vouch" not in plain


def test_a_workspace_call_from_an_older_server_has_no_session_or_vouch() -> None:
    from omnigent.host.frames import HostWorkspaceCallFrame

    decoded = decode_host_frame(
        json.dumps(
            {"kind": "host.workspace_call", "request_id": "r", "workspace": "~/p", "method": "X"}
        )
    )
    assert isinstance(decoded, HostWorkspaceCallFrame)
    assert decoded.session_id is None and decoded.vouch is None


def test_a_review_read_carries_the_servers_ask_for_the_accounts_rights() -> None:
    from omnigent.host.frames import HostWorkspaceCallFrame

    asked = HostWorkspaceCallFrame(
        "r", "~/p", "ListReviewThreads", b"", "conv_1", None, account_rights=True
    )
    assert decode_host_frame(encode_host_frame(asked)) == asked
    # Unasked, it encodes as before, and an older server's frame reads as unasked.
    unasked = HostWorkspaceCallFrame("r", "~/p", "ListReviewThreads", b"", "conv_1")
    assert "account_rights" not in json.loads(encode_host_frame(unasked))
    older = {"kind": "host.workspace_call", "request_id": "r", "workspace": "~/p", "method": "X"}
    decoded = decode_host_frame(json.dumps(older))
    assert isinstance(decoded, HostWorkspaceCallFrame)
    assert decoded.account_rights is False


@pytest.mark.parametrize("stamp", [True, False])
def test_a_workspace_call_carries_the_servers_read_budget_stamp(stamp: bool) -> None:
    from omnigent.host.frames import HostWorkspaceCallFrame

    stamped = HostWorkspaceCallFrame(
        "r",
        "~/p",
        "GetPullRequest",
        b"",
        "conv_1",
        None,
        github_read_budget=stamp,
        github_etag_reads=not stamp,
    )
    encoded = json.loads(encode_host_frame(stamped))
    assert (encoded["github_read_budget"], encoded["github_etag_reads"]) == (stamp, not stamp)
    assert decode_host_frame(encode_host_frame(stamped)) == stamped


def test_an_unstamped_workspace_call_encodes_and_reads_as_an_older_servers() -> None:
    from omnigent.host.frames import HostWorkspaceCallFrame

    unstamped = HostWorkspaceCallFrame("r", "~/p", "GetPullRequest", b"", "conv_1")
    assert not {"github_read_budget", "github_etag_reads"} & set(
        json.loads(encode_host_frame(unstamped))
    )
    older = {"kind": "host.workspace_call", "request_id": "r", "workspace": "~/p", "method": "X"}
    decoded = decode_host_frame(json.dumps(older))
    assert isinstance(decoded, HostWorkspaceCallFrame)
    assert decoded.github_read_budget is None
    assert decoded.github_etag_reads is None
    with pytest.raises(ValueError, match="github_read_budget"):
        decode_host_frame(json.dumps({**older, "github_read_budget": "false"}))
    with pytest.raises(ValueError, match="github_etag_reads"):
        decode_host_frame(json.dumps({**older, "github_etag_reads": "true"}))


@pytest.mark.parametrize("stamp", [True, False])
def test_a_workspace_call_carries_the_servers_working_copy_snapshot_stamp(stamp: bool) -> None:
    from omnigent.host.frames import HostWorkspaceCallFrame

    stamped = HostWorkspaceCallFrame(
        "r", "~/p", "ListWorkingCopyChanges", working_copy_snapshot=stamp
    )
    assert json.loads(encode_host_frame(stamped))["working_copy_snapshot"] is stamp
    assert decode_host_frame(encode_host_frame(stamped)) == stamped
    unstamped = HostWorkspaceCallFrame("r", "~/p", "ReadFile")
    assert "working_copy_snapshot" not in json.loads(encode_host_frame(unstamped))
    older = {"kind": "host.workspace_call", "request_id": "r", "workspace": "~/p", "method": "X"}
    decoded = decode_host_frame(json.dumps(older))
    assert isinstance(decoded, HostWorkspaceCallFrame)
    assert decoded.working_copy_snapshot is None
    with pytest.raises(ValueError, match="working_copy_snapshot"):
        decode_host_frame(json.dumps({**older, "working_copy_snapshot": "true"}))


@pytest.mark.parametrize("account_rights", ["true", 1, ["yes"]])
def test_a_workspace_call_whose_account_rights_are_mistyped_is_refused(
    account_rights: object,
) -> None:
    frame = {
        "kind": "host.workspace_call",
        "request_id": "r",
        "workspace": "~/p",
        "method": "ListReviewThreads",
        "session_id": "conv_1",
        "account_rights": account_rights,
    }
    with pytest.raises(ValueError, match="account_rights"):
        decode_host_frame(json.dumps(frame))


@pytest.mark.parametrize(
    "vouch",
    [
        "server_tracked",
        ["server_tracked"],
        {"server_tracked": "1"},
        {"server_tracked": "true"},
        {"server_tracked": 1},
        {"server_tracked": True, "default_pr_url": 7},
    ],
)
def test_a_workspace_call_whose_vouch_is_mistyped_is_refused(vouch: object) -> None:
    """Only a boolean tracks a PR the host never recorded; the REST query strings don't."""
    frame = {
        "kind": "host.workspace_call",
        "request_id": "r",
        "workspace": "~/p",
        "method": "GetPullRequest",
        "session_id": "conv_1",
        "vouch": vouch,
    }
    with pytest.raises(ValueError, match="vouch"):
        decode_host_frame(json.dumps(frame))


def test_a_workspace_calls_vouch_ignores_keys_it_does_not_know() -> None:
    from omnigent.host.frames import PullRequestVouch

    frame = {
        "kind": "host.workspace_call",
        "request_id": "r",
        "workspace": "~/p",
        "method": "GetPullRequest",
        "session_id": "conv_1",
        "vouch": {"server_tracked": True, "later": ["x"]},
    }
    decoded = decode_host_frame(json.dumps(frame))
    assert decoded.vouch == PullRequestVouch(server_tracked=True)


def test_recovery_request_round_trip_and_legacy_hello_default() -> None:
    frame = HostRecoverSessionsFrame(runners=["alive-runner"])
    assert decode_host_frame(encode_host_frame(frame)) == frame
    hello = decode_host_frame(
        json.dumps(
            {
                "kind": "host.hello",
                "version": "test",
                "frame_protocol_version": 1,
                "name": "sandbox",
            }
        )
    )
    assert isinstance(hello, HostHelloFrame)
    assert hello.recover_interrupted_sessions is False
    hello.recover_interrupted_sessions = True
    assert decode_host_frame(encode_host_frame(hello)).recover_interrupted_sessions is True


@pytest.mark.parametrize(
    ("free_bytes", "total_bytes"),
    [
        (0, 2**63),
        (0, 10**400),
        (True, 100),
        (0, True),
        (1.0, 100),
        (0, 100.0),
    ],
)
def test_disk_status_rejects_out_of_range_byte_counts(free_bytes, total_bytes) -> None:
    # This regression grid guards malformed sizes that can break the owner's host API reads.
    payload = {
        "kind": "host.disk_status",
        "volumes": [{"path": "/workspace", "free_bytes": free_bytes, "total_bytes": total_bytes}],
    }
    with pytest.raises(ValueError):
        decode_host_frame(json.dumps(payload))


def test_disk_status_accepts_maximum_int64_byte_counts() -> None:
    # The valid upper boundary must remain accepted alongside the rejection grid.
    valid = HostDiskStatusFrame(
        volumes=[HostDiskVolume(path="/workspace", free_bytes=2**63 - 1, total_bytes=2**63 - 1)]
    )
    assert decode_host_frame(encode_host_frame(valid)) == valid


def test_chrome_profile_setup_settings_frame_round_trips() -> None:
    from omnigent.host.frames import (
        CAP_CHROME_PROFILE_SETUP,
        HOST_CAPABILITIES,
        HostChromeProfileSetupSettingsFrame,
    )

    frame = HostChromeProfileSetupSettingsFrame(
        profile_setup={
            "setup_start_url": "https://sso.example.com/start",
            "needs_setup_patterns": [r"https://sso\.example\.com/signin.*"],
        }
    )

    assert CAP_CHROME_PROFILE_SETUP in HOST_CAPABILITIES
    assert decode_host_frame(encode_host_frame(frame)) == frame
    with pytest.raises(ValueError, match="profile_setup"):
        decode_host_frame(json.dumps({"kind": "host.chrome_profile_setup_settings"}))


@pytest.mark.parametrize(
    "frame_factory",
    [
        lambda frames: frames.HostChromeProfileSetupFrame(
            request_id="r1", setup_id="s1", session_id="conv_abc123"
        ),
        lambda frames: frames.HostChromeProfileSetupFrame(
            request_id="r1",
            setup_id="s1",
            session_id="conv_abc123",
            start_url="https://sso.example.com/",
        ),
        lambda frames: frames.HostChromeProfileSetupResultFrame(
            request_id="r1", status="already_running", setup_id="s0"
        ),
        lambda frames: frames.HostChromeProfileSetupResultFrame(
            request_id="r1", status="started", setup_id="s1", close_when_done=True
        ),
        lambda frames: frames.HostChromeProfileSetupCancelFrame(request_id="r1", setup_id="s1"),
        lambda frames: frames.HostChromeProfileSetupCancelResultFrame(
            request_id="r1", status="not_found", error="no such setup"
        ),
        lambda frames: frames.HostChromeProfileSetupCompletedFrame(
            setup_id="s1", success=False, reason="abandoned", message="Browser setup stopped."
        ),
        lambda frames: frames.HostChromeProfileSetupCancelFrame(request_id="r1"),
        lambda frames: frames.HostChromeProfileSetupStatusFrame(request_id="r1"),
        lambda frames: frames.HostChromeProfileSetupStatusResultFrame(
            request_id="r1",
            status="ok",
            state="setup_failed",
            started_by_session="conv_1",
            message="Browser setup was cancelled.",
            setup_completed_at="2026-01-01T00:00:00+00:00",
        ),
        lambda frames: frames.HostChromeProfileSetupStatusResultFrame(
            request_id="r1", status="ok", state="idle", sign_in_available=True
        ),
        lambda frames: frames.HostChromeProfileResetFrame(request_id="r1", session_id="conv_1"),
        lambda frames: frames.HostChromeProfileResetResultFrame(request_id="r1", status="ok"),
        lambda frames: frames.HostChromeProfileSetupConfigFrame(request_id="r1"),
        lambda frames: frames.HostChromeProfileSetupConfigFrame(
            request_id="r1",
            save=True,
            profile_setup={
                "setup_start_url": "https://sso.example.com/",
                "needs_setup_match": "prefix",
            },
        ),
        lambda frames: frames.HostChromeProfileSetupConfigResultFrame(
            request_id="r1", status="invalid", error="setup_start_url: Field required"
        ),
        lambda frames: frames.HostChromeProfileSetupConfigResultFrame(
            request_id="r1",
            status="ok",
            profile_setup={"setup_start_url": "https://a.example.com/"},
        ),
        lambda frames: frames.HostChromeProfileSetupConfigResultFrame(
            request_id="r1", status="ok", environment={"setup_start_url": "https://h.example.com/"}
        ),
        lambda frames: frames.HostChromeCopySignInsFrame(request_id="r1", session_id="conv_1"),
        lambda frames: frames.HostChromeCopySignInsFrame(
            request_id="r1", session_id="conv_1", preview=True, domains=["example.com"]
        ),
        lambda frames: frames.HostChromeCopySignInsFrame(
            request_id="r1", session_id="conv_1", all_sites=True
        ),
        lambda frames: frames.HostChromeCopySignInsResultFrame(
            request_id="r1",
            status="ok",
            copied=3,
            domains=["example.com", "absent.test", "strict.example"],
            domains_copied=["example.com", "strict.example"],
            domains_without_cookies=["absent.test"],
            domains_rejected=["strict.example"],
            skipped=2,
            source_profile="Work",
        ),
        lambda frames: frames.HostChromeCopySignInsResultFrame(
            request_id="r1", status="failed", error="Chrome stopped answering.", copied=0
        ),
        lambda frames: frames.HostChromeCopySignInsResultFrame(
            request_id="r1", status="refused", reason="keychain_denied", error="Denied."
        ),
        lambda frames: frames.HostChromeBrowserConfigFrame(request_id="r1"),
        lambda frames: frames.HostChromeBrowserConfigFrame(
            request_id="r1", save=True, enabled=True
        ),
        lambda frames: frames.HostChromeBrowserConfigResultFrame(
            request_id="r1", status="ok", enabled=True, saved=True, requested_by_flag=True
        ),
        lambda frames: frames.HostChromeBrowserConfigResultFrame(
            request_id="r1", status="unavailable", external=True, error="Another Chrome."
        ),
    ],
)
def test_chrome_profile_setup_frames_round_trip(frame_factory: Callable[..., object]) -> None:
    from omnigent.host import frames

    frame = frame_factory(frames)

    assert frames.CAP_CHROME_PROFILE_SETUP_FLOW in frames.HOST_CAPABILITIES
    assert frames.decode_host_frame(frames.encode_host_frame(frame)) == frame  # type: ignore[arg-type]


def test_a_setup_frame_without_a_start_page_is_encoded_as_before() -> None:
    from omnigent.host import frames

    encoded = json.loads(
        frames.encode_host_frame(
            frames.HostChromeProfileSetupFrame(request_id="r1", setup_id="s1", session_id="c1")
        )
    )

    assert frames.CAP_CHROME_MANUAL_SIGN_IN in frames.HOST_CAPABILITIES
    assert "start_url" not in encoded


def test_only_macos_hosts_offer_copying_from_chrome() -> None:
    import sys

    from omnigent.host import frames

    # The copy reads Chrome's key from the macOS Keychain; elsewhere it would only refuse.
    assert (frames.CAP_CHROME_COPY_SIGN_INS in frames.HOST_CAPABILITIES) == (
        sys.platform == "darwin"
    )
