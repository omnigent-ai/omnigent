"""One request's shared session reads."""

from types import SimpleNamespace
from uuid import UUID, uuid4

from omnigent.server.session_reads import RequestSessionReads, request_session_reads


class _CountingSessions:
    def __init__(self, known: dict[str, object]) -> None:
        self.known = known
        self.reads: list[str] = []

    def get_conversation(self, conversation_id: str):
        self.reads.append(conversation_id)
        return self.known.get(conversation_id.replace("-", ""))


def test_each_session_is_read_once_and_a_miss_is_remembered() -> None:
    session_id = uuid4().hex
    session = object()
    sessions = _CountingSessions({session_id: session})
    reads = RequestSessionReads(sessions)

    dashed = str(UUID(session_id))
    assert reads.get_conversation(session_id) is session
    assert reads.get_conversation(dashed) is session
    missing = uuid4().hex
    assert reads.get_conversation(missing) is None
    assert reads.get_conversation(missing) is None
    assert sessions.reads == [session_id, missing]


def test_a_request_keeps_one_set_of_reads() -> None:
    request = SimpleNamespace(state=SimpleNamespace())
    sessions = _CountingSessions({})
    first = request_session_reads(request, sessions)  # type: ignore[arg-type]
    assert request_session_reads(request, sessions) is first  # type: ignore[arg-type]
    other = SimpleNamespace(state=SimpleNamespace())
    assert request_session_reads(other, sessions) is not first  # type: ignore[arg-type]
