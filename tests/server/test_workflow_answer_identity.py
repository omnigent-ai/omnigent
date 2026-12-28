"""How the server labels who sent a workflow answer, from facts it verified itself."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.session_journal import workflow_answer_identity

_COOKIE = "ap_session"
_BROWSER = "Mozilla/5.0 (Macintosh) AppleWebKit/605.1.15"


class _CookieAuth:
    """Accounts-mode auth: the session cookie or a bearer token names the user."""

    _source = "accounts"
    session_cookie_name = _COOKIE

    def get_user_id(self, request: Request) -> str | None:
        if request.cookies.get(_COOKIE) or request.headers.get("Authorization"):
            return "alice@example.com"
        return None


def _request(headers: dict[str, str]) -> Request:
    raw = [(key.lower().encode(), value.encode()) for key, value in headers.items()]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw})


@pytest.mark.parametrize(
    ("headers", "source", "authenticated_by"),
    [
        ({"Cookie": f"{_COOKIE}=jwt", "User-Agent": _BROWSER}, "web_form", "session_cookie"),
        (
            {"Cookie": f"{_COOKIE}=jwt", "User-Agent": _BROWSER, "X-Omnigent-Client": "desktop"},
            "web_form",
            "session_cookie",
        ),
        # A declared non-app surface narrows a browser's answer out of the form.
        (
            {"Cookie": f"{_COOKIE}=jwt", "User-Agent": _BROWSER, "X-Omnigent-Client": "cli"},
            "api",
            "session_cookie",
        ),
        # A declared app surface cannot turn a script's user agent into the form.
        (
            {"Cookie": f"{_COOKIE}=jwt", "User-Agent": "curl/8.7.1", "X-Omnigent-Client": "web"},
            "api",
            "session_cookie",
        ),
        # Claiming to be the web app does not make a bearer token a person in the form.
        (
            {"Authorization": "Bearer jwt", "X-Omnigent-Client": "web", "User-Agent": _BROWSER},
            "api",
            "bearer",
        ),
        # A signed-in cookie from a script is still not the app's form.
        ({"Cookie": f"{_COOKIE}=jwt", "User-Agent": "curl/8.7.1"}, "api", "session_cookie"),
        # Runner headers that no session verifies are not a harness, nor a person's form.
        (
            {
                "Cookie": f"{_COOKIE}=jwt",
                "User-Agent": _BROWSER,
                ORCHESTRATION_SOURCE_HEADER: "s1",
            },
            "api",
            "session_cookie",
        ),
        ({"User-Agent": _BROWSER}, "api", "none"),
    ],
    ids=[
        "web_cookie",
        "desktop_cookie",
        "cookie_declared_cli",
        "cookie_script_declares_web",
        "bearer_claiming_web",
        "cookie_from_script",
        "unverified_runner_header_with_cookie",
        "anonymous",
    ],
)
def test_only_a_signed_in_app_session_counts_as_a_person_in_the_form(
    headers: dict[str, str], source: str, authenticated_by: str
) -> None:
    identity = workflow_answer_identity("s1", _request(headers), _CookieAuth(), None, None)  # type: ignore[arg-type]
    assert (identity["source"], identity["authenticated_by"]) == (source, authenticated_by)
    expected_user = None if authenticated_by == "none" else "alice@example.com"
    assert identity["answered_by"] == expected_user


def test_single_user_mode_names_nobody() -> None:
    identity = workflow_answer_identity("s1", _request({"User-Agent": _BROWSER}), None, None, None)  # type: ignore[arg-type]
    assert identity == {"source": "api", "authenticated_by": "none", "answered_by": None}


def test_a_runner_verified_for_another_session_is_not_the_harness(monkeypatch) -> None:
    """A verified runner counts as the harness only for the session it runs."""
    from omnigent.server import session_journal
    from omnigent.server.routes._agent_origin import AgentOrigin

    monkeypatch.setattr(
        session_journal,
        "resolve_agent_origin",
        lambda *args, **kwargs: AgentOrigin(is_agent=True, session_ids=frozenset({"other"})),
    )
    identity = workflow_answer_identity("s1", _request({}), None, None, None)  # type: ignore[arg-type]
    assert identity["source"] == "api"
    own = workflow_answer_identity("other", _request({}), None, None, None)  # type: ignore[arg-type]
    assert own["source"] == "harness"


def test_header_mode_with_a_bearer_header_is_a_proxy_identity(monkeypatch) -> None:
    from omnigent.server import session_journal
    from omnigent.server.routes._agent_origin import AgentOrigin

    class _HeaderAuth:
        _source = "header"
        session_cookie_name = None

        def get_user_id(self, request):
            return "alice@example.com"

    monkeypatch.setattr(
        session_journal,
        "resolve_agent_origin",
        lambda *args, **kwargs: AgentOrigin(is_agent=False),
    )
    identity = workflow_answer_identity(
        "s1",
        _request({"Authorization": "Bearer not-a-real-token", "User-Agent": _BROWSER}),
        _HeaderAuth(),  # type: ignore[arg-type]
        None,
        None,
    )
    assert identity["authenticated_by"] == "proxy_header"
    assert identity["source"] == "api"


@pytest.mark.anyio
async def test_a_non_request_caller_is_recorded_as_api_not_harness(monkeypatch) -> None:
    from omnigent.server import session_journal

    recorded: list[dict] = []

    class _Captured:
        def record_workflow_answer(self, record):
            recorded.append(record)
            return True

    monkeypatch.setattr(session_journal, "open_store", lambda _cs: _Captured())
    question = {"request_id": "r1", "step": "s", "questions": []}
    await session_journal.record_workflow_answer(
        None,
        None,
        object(),
        None,
        "s1",
        {"action": "accept", "content": {}, "elicitation_id": "e"},
        question,
    )
    assert recorded and recorded[0]["source"] == "api"
    assert recorded[0]["authenticated_by"] == "none"


def test_a_custom_provider_is_other_even_with_a_bearer_header(monkeypatch) -> None:
    from omnigent.server import session_journal
    from omnigent.server.routes._agent_origin import AgentOrigin

    class _CustomAuth:
        session_cookie_name = None

        def get_user_id(self, request):
            return "alice@example.com"

    monkeypatch.setattr(
        session_journal,
        "resolve_agent_origin",
        lambda *args, **kwargs: AgentOrigin(is_agent=False),
    )
    identity = workflow_answer_identity(
        "s1",
        _request({"X-API-Key": "k", "Authorization": "Bearer ignored", "User-Agent": _BROWSER}),
        _CustomAuth(),  # type: ignore[arg-type]
        None,
        None,
    )
    assert identity == {
        "source": "api",
        "authenticated_by": "other",
        "answered_by": "alice@example.com",
    }
