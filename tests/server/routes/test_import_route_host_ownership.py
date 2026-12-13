"""Importing a session onto a host requires owning that host.

``POST /v1/imports`` binds a new session to a caller-supplied ``host_id``. The
same owner check as session creation must run before the binding, because a
later message relaunches the session on whatever host the row points at, so a
caller must not be able to bind to a host another user owns.

A non-owner is rejected with 403; the owner's import reaches the create step
with the host bound.
"""

from __future__ import annotations

import types
import unittest
from typing import Any, cast
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server.routes import imports as imports_module
from omnigent.server.routes.imports import create_imports_router

_ALICE_HOST = "f54bb9272002938a3a934bfcb6bb228a"
_BOB_HOST = "0bdbcc98642553d5daf1ea8277024a68"


class _ReachedCreate(Exception):
    """Sentinel raised by the fake create_conversation to prove the ownership
    gate let the caller through and the create was reached with a bound host."""


class _FakeConversationStore:
    """External dependency, not the subject under test: records whether
    create_conversation is reached and with which host_id, and short-circuits
    the post-create tail so the test only exercises the ownership gate."""

    def __init__(self) -> None:
        self.create_calls: list[str | None] = []

    def find_conversation_by_external_session_id(self, _external_session_id: str):
        return None

    def get_conversation(self, _conversation_id: str):
        # The import route looks up the import's own id before the external id.
        return None

    def create_conversation(self, **kwargs):
        self.create_calls.append(kwargs.get("host_id"))
        raise _ReachedCreate


def _fake_host_store(owner: str):
    # resolve_host_owner reads only host.user_id (and the None miss), so a
    # namespace suffices — no coupling to the Host dataclass constructor.
    return types.SimpleNamespace(get_host=lambda _host_id: types.SimpleNamespace(user_id=owner))


def _app(conversation_store, host_store) -> FastAPI:
    auth_provider = types.SimpleNamespace(get_user_id=lambda _request: "bob")
    agent_store = types.SimpleNamespace(get=lambda _agent_id: object())
    # The stores/auth_provider are duck-typed test doubles standing in for the
    # real protocol implementations; cast past the static parameter types.
    router = create_imports_router(
        cast(Any, conversation_store),
        cast(Any, agent_store),
        auth_provider=cast(Any, auth_provider),
        host_store=cast(Any, host_store),
    )
    app = FastAPI()
    app.include_router(router)
    return app


def _import_body(host_id: str) -> dict:
    return {
        "source": "claude",
        "external_session_id": "poc-1",
        "workspace": "/home/alice/private-repo",
        "host_id": host_id,
        "items": [
            {
                "type": "message",
                "response_id": "r1",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            }
        ],
    }


class ImportHostOwnershipBehaviorTest(unittest.TestCase):
    """POST /v1/imports must owner-check a caller-supplied host_id before binding.

    ``native_coding_agent_for_harness`` / ``builtin_agent_id`` are patched only to
    avoid depending on the harness/agent registry state — the ownership gate,
    the subject under test, runs for real inside ``_persist_import``.
    """

    def setUp(self) -> None:
        self._patches = [
            mock.patch.object(
                imports_module,
                "native_coding_agent_for_harness",
                return_value=types.SimpleNamespace(
                    agent_name="claude-native-ui", display_name="Claude"
                ),
            ),
            mock.patch.object(imports_module, "builtin_agent_id", return_value="ag_builtin"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def test_non_owner_host_id_is_rejected_before_binding(self) -> None:
        conv = _FakeConversationStore()
        client = TestClient(_app(conv, _fake_host_store(owner="alice")))
        resp = client.post("/imports", json=_import_body(_ALICE_HOST))
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(conv.create_calls, [], "host was bound despite failed ownership check")

    def test_owner_host_id_passes_the_gate_and_binds(self) -> None:
        conv = _FakeConversationStore()
        # bob owns this host; the gate must let it through and reach create with
        # the host bound (the fake raises to stop before the post-create tail).
        client = TestClient(
            _app(conv, _fake_host_store(owner="bob")), raise_server_exceptions=False
        )
        client.post("/imports", json=_import_body(_BOB_HOST))
        self.assertEqual(conv.create_calls, [_BOB_HOST])


if __name__ == "__main__":
    unittest.main()
