"""Attachment capability checks across mixed host/runner versions and replicas."""

from unittest.mock import Mock

import pytest

from omnigent.entities import FunctionCallOutputData, MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import HostHelloFrame, decode_host_frame, encode_host_frame
from omnigent.inner.native_attachments import (
    CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
    CAP_FILESYSTEM_ATTACHMENTS,
)
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, decode_frame, encode_frame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._sessions.helpers import (
    _filesystem_attachment_in_history,
    require_filesystem_attachment_runtime,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore


def test_attachment_scan_skips_tool_payloads_but_honors_tool_cutoffs(db_uri: str) -> None:
    class RecordingStore(SqlAlchemyConversationStore):
        decoded = 0

        def _decode_item_data_batch(self, stored: list[str]) -> list[str]:
            self.decoded += len(stored)
            return super()._decode_item_data_batch(stored)

    store = RecordingStore(db_uri)
    files = SqlAlchemyFileStore(db_uri)
    session_id = store.create_conversation().id

    def attachment(filename: str) -> NewConversationItem:
        stored = files.create(filename, bytes=4, session_id=session_id)
        return NewConversationItem(
            type="message",
            response_id=filename,
            data=MessageData(role="user", content=[{"type": "input_file", "file_id": stored.id}]),
        )

    tool = NewConversationItem(
        type="function_call_output",
        response_id="tool",
        data=FunctionCallOutputData(call_id="lookup", output="result"),
    )
    _, cutoff, _ = store.append(session_id, [attachment("old.zip"), tool, attachment("new.zip")])

    assert _filesystem_attachment_in_history(session_id, store, files) == "new.zip"
    assert store.decoded == 2
    assert (
        _filesystem_attachment_in_history(
            session_id, store, files, up_to_response_id=cutoff.response_id
        )
        == "old.zip"
    )
    assert (
        _filesystem_attachment_in_history(session_id, store, files, before_item_id=cutoff.id)
        == "old.zip"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_capable", "runner_capable", "expected"),
    [
        (True, True, None),
        (True, None, None),
        (None, True, None),
        (False, None, ErrorCode.CONFLICT),
        (None, False, ErrorCode.CONFLICT),
        (True, False, ErrorCode.CONFLICT),
        (False, True, ErrorCode.CONFLICT),
        (None, None, ErrorCode.CONFLICT),
    ],
)
@pytest.mark.parametrize(
    "required", [CAP_FILESYSTEM_ATTACHMENTS, CAP_FILESYSTEM_ATTACHMENT_DELIVERY]
)
async def test_connected_builds_must_advertise_attachment_support(
    host_capable: bool | None,
    runner_capable: bool | None,
    expected: str | None,
    required: str,
) -> None:
    """Legacy omitted tokens fail closed, including a stale runner under a new daemon."""
    # A build lacking per-file delivery still advertises the original token.
    older = [] if required == CAP_FILESYSTEM_ATTACHMENTS else [CAP_FILESYSTEM_ATTACHMENTS]
    advertised = {True: [*older, required], False: older}
    hosts = HostRegistry()
    runners = TunnelRegistry()
    if host_capable is not None:
        hello = decode_host_frame(
            encode_host_frame(
                HostHelloFrame(
                    version="0.14.0",
                    frame_protocol_version=1,
                    name="host",
                    capabilities=advertised[host_capable],
                )
            )
        )
        assert isinstance(hello, HostHelloFrame)
        hosts.register("host_test", Mock(), hello, owner=None)
    if runner_capable is not None:
        hello = decode_frame(
            encode_frame(
                HelloFrame(
                    runner_version="0.14.0",
                    frame_protocol_version=1,
                    capabilities=advertised[runner_capable],
                )
            )
        )
        assert isinstance(hello, HelloFrame)
        runners.register("runner_test", Mock(), hello)
    kwargs = {
        "host_id": "host_test" if host_capable is not None else None,
        "runner_id": "runner_test" if runner_capable is not None else None,
        "host_registry": hosts,
        "tunnel_registry": runners,
        "capability": required,
    }
    if expected is None:
        require_filesystem_attachment_runtime(**kwargs)
    else:
        with pytest.raises(OmnigentError) as error:
            require_filesystem_attachment_runtime(**kwargs)
        assert error.value.code == expected


def test_attachment_check_on_wrong_replica_keeps_retry_signal() -> None:
    """Replica-local absence must not turn a reachable host into an upgrade error."""
    router = Mock()
    router.host_is_on_another_replica.return_value = True
    with pytest.raises(OmnigentError) as error:
        require_filesystem_attachment_runtime(
            host_id="host_remote",
            runner_id="runner_remote",
            host_registry=HostRegistry(),
            tunnel_registry=TunnelRegistry(),
            runner_router=router,
        )
    assert error.value.code == ErrorCode.WRONG_REPLICA
    router.host_is_on_another_replica.assert_called_once_with("host_remote")
