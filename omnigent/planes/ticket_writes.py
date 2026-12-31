"""Shared dispatch and caller-facing errors for the optional ticket writer."""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.planes.api import (
    CommentReceipt,
    IntakeReceipt,
    TicketCommentRequest,
    TicketCreateRequest,
    TicketIntakeRequest,
    TicketReceipt,
    TicketUpdateRequest,
    TicketWriteActor,
    TicketWriteError,
    TicketWrites,
)
from omnigent.server.feature_flags import deployment_gate_enabled
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime

type WriteRequest = (
    TicketCreateRequest | TicketUpdateRequest | TicketCommentRequest | TicketIntakeRequest
)
type WriteReceipt = TicketReceipt | CommentReceipt | IntakeReceipt


class TicketWriteNotSent(Exception):
    """The transport proved the remote write did not run; use the original local action."""


def ticket_write_actor(source: Conversation, user_id: str | None) -> TicketWriteActor:
    """Send claims from the verified source, without transporting its authority."""
    return TicketWriteActor(
        session_id=source.id,
        user_id=user_id,
        agent_identity_id=source.labels.get(PROJECT_IDENTITY_LABEL_KEY),
    )


async def invoke_ticket_writer(
    writer: TicketWrites, request: WriteRequest
) -> WriteReceipt | TicketWriteError:
    """Dispatch once through the installed writer or the receiver."""
    if isinstance(request, TicketCreateRequest):
        return await writer.create(request)
    if isinstance(request, TicketUpdateRequest):
        return await writer.update(request)
    if isinstance(request, TicketCommentRequest):
        return await writer.comment(request)
    return await writer.intake(request)


class TicketWriteFailure(OmnigentError):
    """Preserve a writer's status at public routes and its message in tools."""

    def __init__(self, error: TicketWriteError) -> None:
        self.error = error
        super().__init__(
            error.message,
            code={
                "resource_not_found": ErrorCode.NOT_FOUND,
                "refused": ErrorCode.FORBIDDEN,
                "invalid": ErrorCode.INVALID_INPUT,
                "conflict": ErrorCode.CONFLICT,
                "outcome_unknown": ErrorCode.STORAGE_UNAVAILABLE,
                "rate_limited": ErrorCode.RATE_LIMITED,
                "storage_unavailable": ErrorCode.STORAGE_UNAVAILABLE,
            }[error.code],
            fields={"ticket_write_code": error.code},
        )

    @property
    def http_status(self) -> int:
        return self.error.status_code


async def dispatch_ticket_write(
    factory: "FactoryRuntime", prepare: Callable[[], Awaitable[WriteRequest]]
) -> dict[str, Any] | None:
    """Read the live gate before preparing claims; None selects the unchanged local action."""
    writer = factory.ticket_writes
    if writer is None or not deployment_gate_enabled(
        factory.ticket_writes_enabled, "ticket_writes"
    ):
        return None
    try:
        request = await prepare()
        if (
            isinstance(request, (TicketUpdateRequest, TicketCommentRequest))
            and request.expected_last_position is not None
        ):
            if getattr(writer, "supports_expected_last_position", False) is not True:
                raise OmnigentError(
                    "Guarded ticket writes are unavailable on this writer",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                )
        result = await invoke_ticket_writer(writer, request)
    except TicketWriteNotSent:
        return None
    if isinstance(result, TicketWriteError):
        if result.code == "rate_limited":
            from omnigent.factory.intake import ticket_write_rate_limit_error

            raise ticket_write_rate_limit_error(result.message, result.retry_after)
        raise TicketWriteFailure(result)
    return result.model_dump(mode="json")
