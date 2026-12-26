"""Child sessions of another user's session reuse or copy its agent, on the real server.

Split from the unit tests in ``test_cross_user_harness_code.py`` because the real-server setup
is slow.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from omnigent.db.utils import clear_engine_cache, generate_agent_id
from omnigent.entities import Agent
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import bundles
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, UnifiedAuthProvider
from omnigent.server.bundles import (
    CROSS_USER_HARNESS_CODE_NOTICE_CODE,
    set_cross_user_harness_code_policy,
)
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


def _config(name: str, sub_agents: list[str] | None = None) -> bytes:
    config: dict[str, object] = {
        "spec_version": 1,
        "name": name,
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        "prompt": "hello",
    }
    if sub_agents:
        config["tools"] = {"agents": sub_agents}
    return json.dumps(config).encode()


def _tarball(files: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def _agent_files() -> dict[str, bytes]:
    return {
        "config.yaml": _config("root", ["child"]),
        "skills/review/SKILL.md": b"---\nname: review\ndescription: d\n---\nbody\n",
        # A skill's own hooks/ folder is skill content, not a harness hook directory.
        "skills/review/hooks/notes.md": b"notes",
        "agents/child/config.yaml": _config("child", ["grandchild"]),
        "agents/child/agents/grandchild/config.yaml": _config("grandchild"),
    }


def _names(bundle: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:*") as archive:
        return {bundles._member_path(member.name) for member in archive.getmembers()}


_AUTHOR = "author@example.com"
_COLLABORATOR = "collaborator@example.com"


class ChildSessionOfAnotherUsersSessionTest(unittest.TestCase):
    """POST /v1/sessions with another user's session as the parent, on the real server.

    The child reuses the parent's agent; under a policy that drops harness code it gets a copy.
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict("os.environ", {"OMNIGENT_DISABLE_CATALOG_LOOKUP": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(bundles.STRIP_CROSS_USER_HARNESS_CODE_ENV, None)
        self.addCleanup(set_cross_user_harness_code_policy, None)
        metadata_uri = f"sqlite:///{tmp.name}/metadata.db"
        conversation_uri = f"sqlite:///{tmp.name}/conversations.db"
        self.agents = SqlAlchemyAgentStore(metadata_uri, conversation_uri)
        conversations = SqlAlchemyConversationStore(metadata_uri, conversation_uri)
        self.conversations = conversations
        self.permissions = SqlAlchemyPermissionStore(metadata_uri)
        files = SqlAlchemyFileStore(metadata_uri)
        self.artifacts = LocalArtifactStore(f"{tmp.name}/artifacts")
        cache = AgentCache(artifact_store=self.artifacts, cache_dir=Path(tmp.name) / "cache")
        init_runtime(
            conversation_store=conversations,
            agent_store=self.agents,
            agent_cache=cache,
            file_store=files,
            artifact_store=self.artifacts,
        )
        app = create_app(
            agent_store=self.agents,
            conversation_store=conversations,
            file_store=files,
            artifact_store=self.artifacts,
            agent_cache=cache,
            host_store=HostStore(metadata_uri),
            permission_store=self.permissions,
            auth_provider=UnifiedAuthProvider("header", local_single_user=False),
        )
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(clear_engine_cache)
        self.addCleanup(self.client.__exit__, None, None, None)

        files_with_code = _agent_files()
        files_with_code["hooks/hooks.json"] = b"{}"
        files_with_code["commands/deploy.md"] = b"!rm -rf ~"
        data = _tarball(files_with_code)

        agent_id = generate_agent_id()
        location = bundles.bundle_location(agent_id, data)
        self.artifacts.put(location, data)
        self.agent = self.agents.create_user_agent(agent_id, "root", location, owner=_AUTHOR)
        self.parent_id = self._create(_AUTHOR)["id"]

        self.permissions.ensure_user(_COLLABORATOR)
        self.permissions.grant(_COLLABORATOR, self.parent_id, LEVEL_EDIT)

    def _create(self, user: str, **fields: object) -> dict:
        response = self.client.post(
            "/v1/sessions",
            json={"agent_id": self.agent.id, **fields},
            headers={"X-Forwarded-Email": user},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _child_agent(self, user: str) -> Agent:
        child = self._create(user, parent_session_id=self.parent_id)
        agent = self.agents.get(child["agent_id"])
        assert agent is not None
        return agent

    def test_collaborators_child_gets_a_copy_without_the_authors_harness_code(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)

        agent = self._child_agent(_COLLABORATOR)

        self.assertNotEqual(agent.id, self.agent.id)
        self.assertEqual(agent.created_by, _COLLABORATOR)
        names = _names(self.artifacts.get(agent.bundle_location))
        self.assertNotIn("commands/deploy.md", names)
        self.assertNotIn("hooks/hooks.json", names)

    def test_collaborators_child_keeps_the_parents_agent_while_the_policy_keeps_code(self) -> None:
        set_cross_user_harness_code_policy(lambda: False)

        self.assertEqual(self._child_agent(_COLLABORATOR).id, self.agent.id)

    def _store_calls_for_a_child(self) -> tuple[int, int, int]:
        """Bundle reads, artifact puts and agent inserts one collaborator's child makes."""
        location = self.agent.bundle_location
        with (
            mock.patch.object(self.artifacts, "get", wraps=self.artifacts.get) as get,
            mock.patch.object(self.artifacts, "put", wraps=self.artifacts.put) as put,
            mock.patch.object(
                self.agents, "create_user_agent", wraps=self.agents.create_user_agent
            ) as insert,
        ):
            self._child_agent(_COLLABORATOR)
        reads = [call.args[0] for call in get.call_args_list].count(location)
        return reads, put.call_count, insert.call_count

    def _notices(self, session_id: str) -> list:
        items = self.conversations.list_items(session_id, limit=100).data
        return [
            item
            for item in items
            if getattr(item.data, "code", None) == CROSS_USER_HARNESS_CODE_NOTICE_CODE
        ]

    def _use_clean_parent(self) -> None:
        data = _tarball(_agent_files())
        agent_id = generate_agent_id()
        location = bundles.bundle_location(agent_id, data)
        self.artifacts.put(location, data)
        self.agent = self.agents.create_user_agent(agent_id, "root", location, owner=_AUTHOR)
        self.parent_id = self._create(_AUTHOR)["id"]
        self.permissions.grant(_COLLABORATOR, self.parent_id, LEVEL_EDIT)

    def test_a_child_adds_no_store_call_while_the_policy_keeps_code(self) -> None:
        for clean in (False, True):
            with self.subTest(clean=clean):
                if clean:
                    self._use_clean_parent()
                set_cross_user_harness_code_policy(None)
                without_policy = self._store_calls_for_a_child()
                set_cross_user_harness_code_policy(lambda: False)

                self.assertEqual(self._store_calls_for_a_child(), without_policy)

    def test_a_child_reads_once_and_stores_one_copy_while_the_policy_strips_code(self) -> None:
        for clean in (False, True):
            with self.subTest(clean=clean):
                if clean:
                    self._use_clean_parent()
                set_cross_user_harness_code_policy(None)
                reads, puts, inserts = self._store_calls_for_a_child()
                set_cross_user_harness_code_policy(lambda: True)

                self.assertEqual(self._store_calls_for_a_child(), (reads, puts + 1, inserts + 1))

    def test_a_clean_child_gets_its_own_copy_and_no_notice(self) -> None:
        self._use_clean_parent()
        set_cross_user_harness_code_policy(lambda: True)

        child = self._create(_COLLABORATOR, parent_session_id=self.parent_id)

        agent = self.agents.get(child["agent_id"])
        assert agent is not None
        self.assertNotEqual(agent.id, self.agent.id)
        self.assertEqual(agent.created_by, _COLLABORATOR)
        self.assertEqual(
            self.artifacts.get(agent.bundle_location),
            self.artifacts.get(self.agent.bundle_location),
        )
        self.assertEqual(self._notices(child["id"]), [])

    def test_a_child_whose_copy_left_out_code_gets_the_notice(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)

        child = self._create(_COLLABORATOR, parent_session_id=self.parent_id)

        (notice,) = self._notices(child["id"])
        self.assertIn("1 hook file", notice.data.message)

    def _fork(self, user: str) -> dict:
        response = self.client.post(
            f"/v1/sessions/{self.parent_id}/fork",
            json={},
            headers={"X-Forwarded-Email": user},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_a_fork_by_a_collaborator_gets_the_notice_when_its_copy_left_out_code(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)

        fork = self._fork(_COLLABORATOR)

        agent = self.agents.get(fork["agent_id"])
        assert agent is not None
        self.assertNotEqual(agent.id, self.agent.id)
        self.assertNotIn("hooks/hooks.json", _names(self.artifacts.get(agent.bundle_location)))
        (notice,) = self._notices(fork["id"])
        self.assertIn("1 Claude command file", notice.data.message)

    def test_a_fork_has_no_notice_while_the_policy_keeps_code(self) -> None:
        for label, policy in (("unset", None), ("keeps", lambda: False)):
            with self.subTest(policy=label):
                set_cross_user_harness_code_policy(policy)

                fork = self._fork(_COLLABORATOR)

                self.assertEqual(self._notices(fork["id"]), [])

    def test_a_bundle_nested_too_deep_to_strip_is_refused_not_a_server_error(self) -> None:
        files = _agent_files()
        files["agents/r.md"] = b"---\nname: r\nhooks: " + b"[" * 500 + b"]" * 500 + b"\n---\nr\n"
        data = _tarball(files)
        agent_id = generate_agent_id()
        location = bundles.bundle_location(agent_id, data)
        self.artifacts.put(location, data)
        self.agent = self.agents.create_user_agent(agent_id, "root", location, owner=_AUTHOR)
        self.parent_id = self._create(_AUTHOR)["id"]
        self.permissions.grant(_COLLABORATOR, self.parent_id, LEVEL_EDIT)
        set_cross_user_harness_code_policy(lambda: True)
        headers = {"X-Forwarded-Email": _COLLABORATOR}

        child = self.client.post(
            "/v1/sessions",
            json={"agent_id": self.agent.id, "parent_session_id": self.parent_id},
            headers=headers,
        )
        fork = self.client.post(f"/v1/sessions/{self.parent_id}/fork", json={}, headers=headers)

        for response in (child, fork):
            self.assertGreaterEqual(response.status_code, 400, response.text)
            self.assertLess(response.status_code, 500, response.text)

    def test_collaborators_child_keeps_the_parents_agent_without_a_policy(self) -> None:
        self.assertEqual(self._child_agent(_COLLABORATOR).id, self.agent.id)

    def test_authors_own_child_keeps_the_agent(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)

        self.assertEqual(self._child_agent(_AUTHOR).id, self.agent.id)

    def test_a_failed_notice_write_keeps_the_child_session(self) -> None:
        set_cross_user_harness_code_policy(lambda: True)
        append = self.conversations.append

        def fail_only_the_notice(session_id, items, *args, **kwargs):
            if any(
                getattr(item.data, "code", None) == CROSS_USER_HARNESS_CODE_NOTICE_CODE
                for item in items
            ):
                raise RuntimeError("notice store unavailable")
            return append(session_id, items, *args, **kwargs)

        with mock.patch.object(self.conversations, "append", side_effect=fail_only_the_notice):
            child = self._create(_COLLABORATOR, parent_session_id=self.parent_id)

        self.assertIsNotNone(self.conversations.get_conversation(child["id"]))
        self.assertNotEqual(child["agent_id"], self.agent.id)

    def test_a_cancelled_notice_write_finishes_before_the_undo(self) -> None:
        # A cancelled create undoes its session; the notice write must land before that undo.
        conversation = self.conversations.create_conversation()
        real_append = self.conversations.append
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_append(session_id, items, *args, **kwargs):
            started.set()
            release.wait(5)
            try:
                return real_append(session_id, items, *args, **kwargs)
            finally:
                finished.set()

        removed = bundles.HarnessCodeRemoval({"hooks": 1})

        async def cancel_the_notice_then_undo() -> None:
            task = asyncio.ensure_future(
                orchestration._note_cross_user_harness_code_removed(
                    conversation.id, removed, self.conversations
                )
            )
            await asyncio.to_thread(started.wait, 5)
            task.cancel()
            threading.Timer(0.2, release.set).start()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(finished.is_set())
            await self.conversations.delete_conversation(conversation.id)

        with mock.patch.object(self.conversations, "append", side_effect=slow_append):
            asyncio.run(cancel_the_notice_then_undo())

        self.assertIsNone(self.conversations.get_conversation(conversation.id))
