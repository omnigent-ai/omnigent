"""The router-session check, for session ids that aren't 32 hex, as some deployments use."""

from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.router_source import require_router_source
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

# A decimal session id, which normalize_uuid passes through unchanged.
SESSION = "9007199254740993"
TOKEN = "tunnel-binding-token"


@pytest.mark.parametrize(
    ("header", "accepted"),
    [(SESSION, True), ("9007199254740995", False)],
    ids=["its own id", "another decimal id"],
)
def test_a_decimal_session_id_is_compared_as_given(header: str, accepted: bool) -> None:
    project = SimpleNamespace(id="project")
    source = SimpleNamespace(id=SESSION, runner_id=token_bound_runner_id(TOKEN), labels={})
    sessions = SimpleNamespace(
        get_conversation=lambda session_id, **_: source if session_id == SESSION else None
    )
    checked: list[Any] = []
    factory = SimpleNamespace(
        conversation_store=sessions,
        project=lambda _project_id: project,
        project_active=lambda _project: True,
        live_router_session=lambda _project, conversation=None, **_: source,
        require_coordination=lambda *args, **kwargs: checked.append(args),
    )
    request = SimpleNamespace(
        headers={"X-Omnigent-Session-Id": header, RUNNER_TUNNEL_TOKEN_HEADER: TOKEN}
    )
    caller = SimpleNamespace(source_session_id=SESSION, project=project)
    refusal = OmnigentError("Only the router", code=ErrorCode.FORBIDDEN)
    if accepted:
        assert require_router_source(
            request, factory, caller, action="Choosing", refusal=refusal
        ) == (source, project)
        assert checked == [(SESSION, "Choosing")]
    else:
        with pytest.raises(OmnigentError) as raised:
            require_router_source(request, factory, caller, action="Choosing", refusal=refusal)
        assert raised.value is refusal and checked == []
