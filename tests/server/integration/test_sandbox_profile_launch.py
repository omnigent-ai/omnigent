"""Accepted sandbox profiles reach real create, fork, wake, and replacement flows."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient, Response

from omnigent.entities import MessageData, NewConversationItem
from omnigent.host.frames import HostHelloFrame
from omnigent.onboarding.sandboxes.profiles import (
    SandboxProfileAccessDenied,
    SandboxProfileContext,
)
from omnigent.server.managed_hosts import ManagedLaunch, is_move_claim
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.orchestration import _run_managed_launch
from omnigent.server.routes._workspace_validation import WorkspaceValidationError
from omnigent.server.sandbox_profiles import SandboxProfileCatalog
from omnigent.server.scheduled.dispatch_scheduler import StartupLease
from omnigent.server.scheduled.fire import (
    _STAGED_LAUNCH_ERRORS,
    ClaimedRunExecutor,
    FireDeps,
    _continued_host_binding,
    _make_managed_sandbox_start,
    _session_labels,
)
from omnigent.server.scheduled.schedule import (
    continued_sandbox_host_id,
    occurrence_host_id,
    scheduled_trigger_key,
)
from omnigent.server.startup_inputs import STARTUP_LABEL
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.polling import poll_until_async
from tests._helpers.session import bundle_files
from tests.server.helpers import (
    HostStartInvocation,
    observe_activity,
    register_test_runner,
)
from tests.server.integration._sandbox_profile_support import (
    _OTHER_USER,
    _OWNER,
    _PROVIDER_CONFIG,
    _PROVIDER_PROFILE,
    _Env,
    _Launcher,
    _ProviderLauncher,
)
from tests.server.integration._sandbox_profile_support import env as env

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("controller", [False, True])
@pytest.mark.parametrize("operation", ["wake", "relaunch", "replace-missing"])
async def test_unprofiled_session_survives_provider_opt_in(env, controller, operation):
    from omnigent.onboarding.sandboxes.base import SandboxGoneError
    from omnigent.server.feature_flags import Feature, FeatureFlags
    from omnigent.server.managed_hosts import ManagedSandboxDeployment

    class LegacyLauncher(_Launcher):
        provider = env.provider

    class UpgradedLauncher(_ProviderLauncher):
        supports_sandbox_profile_lookup = controller
        provision = _Launcher.provision
        resume = _Launcher.resume

        def list_profiles(self, context):
            if context.sandbox_id is not None:
                if env.recording.gone:
                    raise SandboxGoneError("Legacy sandbox is gone")
                return None
            return super().list_profiles(context)

    enabled_config = dataclasses.replace(
        env.app.state.sandbox_config.default,
        launcher_factory=lambda: UpgradedLauncher(env.recording, env.hosts, owner=_OWNER),
    )
    env.app.state.feature_flags = FeatureFlags(frozenset())
    env.app.state.sandbox_profiles = None
    env.app.state.sandbox_config = ManagedSandboxDeployment.single(
        dataclasses.replace(
            enabled_config,
            manages_profiles=False,
            launcher_factory=lambda: LegacyLauncher(env.recording, env.hosts, owner=_OWNER),
        )
    )
    session_id = await env.settled(await env.create("json"))
    before = env.conversations.get_conversation(session_id)
    assert env.recording.allocations == [None]
    # A long-lived host accumulates many older unprofiled sessions.
    for _ in range(250):
        env.conversations.create_conversation(host_id=before.host_id, workspace="/workspace")

    env.app.state.feature_flags = FeatureFlags(frozenset({Feature.SANDBOX_PROFILES}))
    env.app.state.sandbox_config = ManagedSandboxDeployment.single(enabled_config)
    env.app.state.sandbox_profiles = SandboxProfileCatalog(
        env.conversations, env.app.state.sandbox_config, env.hosts
    )
    env.hosts.set_offline(before.host_id)
    env.recording.gone = operation == "replace-missing"
    if operation == "relaunch":
        env.app.state.managed_launches.begin(session_id)
        await _run_managed_launch(
            session_id=session_id,
            owner=_OWNER,
            sandbox_config=env.app.state.sandbox_config,
            repos=(),
            tracker=env.app.state.managed_launches,
            conversation_store=env.conversations,
            host_store=env.hosts,
            host_registry=None,
            tunnel_registry=None,
            relaunch_host=env.hosts.get_host(before.host_id),
            sandbox_profiles=env.catalog,
        )
    else:
        await env.wake(session_id)
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is None or launch.error is None
    assert env.conversations.get_conversation(session_id).host_id == before.host_id
    assert env.catalog.get_session_snapshot(session_id) is None
    assert env.recording.selections == []
    assert env.recording.allocations == [None] * (1 if operation == "wake" else 2)
    if operation != "relaunch":
        assert env.recording.resumes == [("profile-sandbox-1", None)]
    response = await env.create("json")
    assert response.status_code == 422
    response = await env.client.post(
        f"/v1/sessions/{session_id}/fork",
        json={"host_type": "managed", "sandbox_provider": env.provider},
    )
    assert response.status_code == 422


@pytest.mark.parametrize("operation", ["wake", "relaunch", "replace-missing"])
async def test_profiled_session_survives_provider_opt_out(env, operation):
    from omnigent.server.managed_hosts import ManagedSandboxDeployment

    class OptedOutLauncher(_Launcher):
        provider = env.provider

    session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    before = env.conversations.get_conversation(session_id)
    assert env.recording.allocations == [_PROVIDER_CONFIG]

    opted_in = env.app.state.sandbox_config
    deployment = ManagedSandboxDeployment.single(
        dataclasses.replace(
            env.app.state.sandbox_config.default,
            manages_profiles=False,
            launcher_factory=lambda: OptedOutLauncher(env.recording, env.hosts, owner=_OWNER),
        )
    )
    env.app.state.sandbox_config = deployment
    env.app.state.sandbox_profiles = SandboxProfileCatalog(
        env.conversations, deployment, env.hosts
    )
    env.hosts.set_offline(before.host_id)
    env.recording.gone = operation == "replace-missing"
    if operation == "relaunch":
        env.app.state.managed_launches.begin(session_id)
        await _run_managed_launch(
            session_id=session_id,
            owner=_OWNER,
            sandbox_config=deployment,
            repos=(),
            tracker=env.app.state.managed_launches,
            conversation_store=env.conversations,
            host_store=env.hosts,
            host_registry=None,
            tunnel_registry=None,
            relaunch_host=env.hosts.get_host(before.host_id),
            sandbox_profiles=env.catalog,
        )
    else:
        await env.wake(session_id)
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is None or launch.error is None
    assert env.conversations.get_conversation(session_id).host_id == before.host_id
    # Launches like a session without a profile; the saved reference is kept.
    assert env.catalog.get_session_snapshot(session_id) is None
    assert env.catalog._store.get_session_snapshot(session_id) is not None
    assert env.recording.allocations == [_PROVIDER_CONFIG] + (
        [] if operation == "wake" else [None]
    )
    if operation != "relaunch":
        assert env.recording.resumes == [("profile-sandbox-1", None)]

    # Opting back in restores the saved profile: the host keeps its id across replacement.
    env.app.state.sandbox_config = opted_in
    env.app.state.sandbox_profiles = SandboxProfileCatalog(env.conversations, opted_in, env.hosts)
    env.recording.gone = False
    await env.wake(session_id)
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is None or launch.error is None
    assert env.catalog.get_session_snapshot(session_id) is not None
    assert env.recording.resumes[-1][1] == _PROVIDER_CONFIG


def _with_default_profile(env: _Env, profile_id: str) -> None:
    from omnigent.server.managed_hosts import ManagedSandboxDeployment

    deployment = ManagedSandboxDeployment.single(
        dataclasses.replace(env.app.state.sandbox_config.default, default_profile_id=profile_id)
    )
    env.app.state.sandbox_config = deployment
    env.app.state.sandbox_profiles = SandboxProfileCatalog(
        env.conversations, deployment, env.hosts
    )


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_create_without_a_selection_takes_the_default_profile(env, transport):
    _with_default_profile(env, "build")
    session_id = await env.settled(await env.create(transport))
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None
    assert (snapshot["id"], snapshot["revision"]) == ("build", _PROVIDER_PROFILE.revision)
    assert env.recording.allocations == [_PROVIDER_CONFIG]
    # Saved like an explicit pick: a wake reauthorizes that exact revision.
    await env.wake(session_id)
    assert env.recording.resumes == [("profile-sandbox-1", _PROVIDER_CONFIG)]


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_create_refuses_a_harness_the_profile_does_not_ship(env, transport):
    env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(
        update={"harnesses": ("claude-native", "pi-native")}
    )
    selection = {
        "sandbox_profile_id": "build",
        "sandbox_profile_revision": _PROVIDER_PROFILE.revision,
    }
    before = env.persisted()
    response = await env.create(transport, **selection)
    assert response.status_code == 412, response.text
    assert response.json()["error"]["code"] == "harness_not_configured"
    assert "Provider build sandbox" in response.json()["error"]["message"]
    assert env.persisted() == before
    assert env.recording.allocations == []

    # A shipped harness passes the check; the launch itself is covered elsewhere.
    env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(update={"harnesses": ("codex",)})
    response = await env.create(transport, **selection)
    assert response.status_code == 201, response.text


def _with_shipped_harnesses(
    env: _Env, shipped: tuple[str, ...] | None, *, profiles: bool = True
) -> None:
    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.server.managed_hosts import ManagedSandboxDeployment

    class PlainLauncher(_Launcher):
        provider = env.provider

    config = dataclasses.replace(env.app.state.sandbox_config.default, shipped_harnesses=shipped)
    if not profiles:
        config = dataclasses.replace(
            config,
            manages_profiles=False,
            launcher_factory=lambda: PlainLauncher(env.recording, env.hosts, owner=_OWNER),
        )
        env.app.state.feature_flags = FeatureFlags(frozenset())
    deployment = ManagedSandboxDeployment.single(config)
    env.app.state.sandbox_config = deployment
    env.app.state.sandbox_profiles = (
        SandboxProfileCatalog(env.conversations, deployment, env.hosts) if profiles else None
    )


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_create_refuses_a_harness_the_provider_does_not_ship(env, transport):
    _with_shipped_harnesses(env, ("claude-native", "pi-native"), profiles=False)
    before = env.persisted()
    response = await env.create(transport)
    assert response.status_code == 412, response.text
    error = response.json()["error"]
    assert error["code"] == "harness_not_configured"
    assert error["message"] == (
        "Harness 'codex' isn't installed on this sandbox. Choose another harness."
    )
    assert env.persisted() == before
    assert env.recording.allocations == []

    # A shipped harness passes the check; the launch itself is covered elsewhere.
    _with_shipped_harnesses(env, ("codex",), profiles=False)
    response = await env.create(transport)
    assert response.status_code == 201, response.text


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_a_profiles_own_harness_list_wins_over_the_providers(env, transport):
    selection = {
        "sandbox_profile_id": "build",
        "sandbox_profile_revision": _PROVIDER_PROFILE.revision,
    }
    _with_shipped_harnesses(env, ("claude-native",))
    # A profile that declares nothing leaves the provider's list in charge.
    response = await env.create(transport, **selection)
    assert response.status_code == 412, response.text
    assert "isn't installed on this sandbox" in response.json()["error"]["message"]
    assert env.recording.allocations == []

    env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(update={"harnesses": ("codex",)})
    response = await env.create(transport, **selection)
    assert response.status_code == 201, response.text

    _with_shipped_harnesses(env, ("codex",))
    env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(
        update={"harnesses": ("claude-native",)}
    )
    response = await env.create(transport, **selection)
    assert response.status_code == 412, response.text
    assert "Provider build sandbox" in response.json()["error"]["message"]


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_children_skip_the_provider_harness_check(env, transport, monkeypatch):
    parent_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    _with_shipped_harnesses(env, ("claude-native",))

    # Without the parent's runner the child gets a sandbox of its own, but under the
    # parent's saved profile reference, which keeps no harness list: not the provider's
    # default image.
    response = await env.create(transport, parent_session_id=parent_id)
    assert response.status_code == 201, response.text

    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "parent-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(parent_id, "parent-runner")
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))

    # On the parent's runner it runs where the parent does.
    response = await env.create(transport, parent_session_id=parent_id)
    assert response.status_code == 201, response.text
    child = env.conversations.get_conversation(
        response.json().get("id", response.json().get("session_id"))
    )
    assert child.runner_id == "parent-runner"
    response = await env.create(transport, sandbox_profile_id="build")
    assert response.status_code == 412, response.text


def _executor_type_bundle(executor_type: str) -> bytes:
    # build_agent_bundle always writes config.harness; this agent names its
    # harness only through executor.type, as SDK agent bundles do.
    config = {
        "spec_version": 1,
        "name": f"{executor_type}-agent",
        "executor": {"type": executor_type},
    }
    return bundle_files({"config.yaml": yaml.dump(config).encode()})


@pytest.mark.parametrize(
    ("executor_type", "shipped", "other"),
    [("claude_sdk", "claude-sdk", "openai-agents"), ("agents_sdk", "openai-agents", "claude-sdk")],
)
async def test_profile_check_matches_executor_type_spellings(env, executor_type, shipped, other):
    selection = {
        "host_type": "managed",
        "sandbox_provider": env.provider,
        "sandbox_profile_id": "build",
        "sandbox_profile_revision": _PROVIDER_PROFILE.revision,
    }

    def upload() -> Any:
        return env.client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(selection)},
            files={
                "bundle": (
                    "agent.tar.gz",
                    _executor_type_bundle(executor_type),
                    "application/gzip",
                )
            },
        )

    env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(update={"harnesses": (other,)})
    refused = await upload()
    assert refused.status_code == 412, refused.text
    assert refused.json()["error"]["code"] == "harness_not_configured"

    env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(update={"harnesses": (shipped,)})
    accepted = await upload()
    assert accepted.status_code == 201, accepted.text
    agent_id = accepted.json()["agent_id"]

    # The saved agent goes through the existing-agent create path.
    for harnesses, status in (((other,), 412), ((shipped,), 201)):
        env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(
            update={"harnesses": harnesses}
        )
        response = await env.client.post("/v1/sessions", json={"agent_id": agent_id, **selection})
        assert response.status_code == status, response.text


async def _hostless_session(env: _Env) -> str:
    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _attach(env: _Env, session_id: str, **body: Any) -> Response:
    return await env.client.post(
        f"/v1/sessions/{session_id}/managed-host", json={"sandbox_provider": env.provider, **body}
    )


async def _attach_and_join(
    env: _Env, session_id: str, **body: Any
) -> tuple[Response, ManagedLaunch | None]:
    # A successful launch leaves the tracker as it settles, so only a watch
    # opened before the request is sure to see it.
    with env.app.state.managed_launches.watch(session_id) as watch:
        response = await _attach(env, session_id, **body)
    return response, watch.seen


async def test_hostless_session_attaches_a_profile_provider_with_its_default_profile(env):
    _with_default_profile(env, "build")
    session_id = await _hostless_session(env)

    response = await _attach(env, session_id)

    assert response.status_code == 202, response.text
    launch = env.app.state.managed_launches.get(session_id)
    if launch is not None:
        await asyncio.wait_for(launch.settled.wait(), timeout=10)
        assert launch.error is None, launch.error
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None and conversation.host_id is not None
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None
    assert (snapshot["id"], snapshot["revision"]) == ("build", _PROVIDER_PROFILE.revision)
    assert env.recording.allocations == [_PROVIDER_CONFIG]
    # The claim was released to the sandbox's binding, not left behind.
    assert not is_move_claim(conversation.runner_id)


@pytest.mark.parametrize(
    "factory_providers",
    [False, True, "fresh-forbidden", "saved-forbidden", "inactive-project"],
    ids=[
        "single-provider",
        "factory-saved-provider",
        "fresh-forbidden",
        "saved-forbidden",
        "inactive-project",
    ],
)
async def test_retried_attach_reuses_the_saved_profile(
    env, db_uri, monkeypatch, factory_providers
):
    # Guards saved-provider retries; missed because an omitted retry used the deployment default.
    if factory_providers:
        from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
        from omnigent.server.feature_flags import Feature, FeatureFlags
        from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

        def launcher(provider):
            instance = _ProviderLauncher(env.recording, env.hosts, owner=_OWNER)
            instance.provider = provider
            return instance

        deployment = dataclasses.replace(
            env.app.state.sandbox_config,
            factory_allowed_providers=("provider-a",),
            configs=tuple(
                dataclasses.replace(
                    env.app.state.sandbox_config.default,
                    provider=provider,
                    default_profile_id="build",
                    launcher_factory=lambda provider=provider: launcher(provider),
                )
                for provider in ("provider-b", "provider-a")
            ),
        )
        env.app.state.sandbox_config = deployment
        env.app.state.sandbox_profiles = SandboxProfileCatalog(
            env.conversations, deployment, env.hosts
        )
        env.app.state.feature_flags = FeatureFlags(
            frozenset({Feature.FACTORY, Feature.SANDBOX_PROFILES})
        )
        project_id = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(project_id, "Retry project", _OWNER)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=_OWNER, changes={"enabled": True}
        )
        if factory_providers == "fresh-forbidden":
            # Guards attach admission; missed because only create had a policy preflight.
            session_id = await _hostless_session(env)
            env.conversations.set_conversation_project(session_id, project_id)
            before = env.persisted()
            before_session = env.conversations.get_conversation(session_id)
            response = await _attach(env, session_id, sandbox_provider="provider-b")
            assert response.status_code == 400, response.text
            assert "isn't allowed for Factory projects" in response.text
            assert env.conversations.get_conversation(session_id) == before_session
            assert env.persisted() == before
            assert env.recording.allocations == []
            return
        provision = _ProviderLauncher.provision

        def fail_provision(self, name):
            raise RuntimeError("Sandbox provision failed")

        monkeypatch.setattr(_ProviderLauncher, "provision", fail_provision)
        first = await env.create("json", project_id=project_id, sandbox_provider=None)
        assert first.status_code == 201, first.text
        session_id = first.json()["id"]
    else:
        _with_default_profile(env, "build")
        session_id = await _hostless_session(env)
        env.recording.selection_error = SandboxProfileAccessDenied("membership revoked")
        first = await _attach(env, session_id)
        assert first.status_code == 202, first.text
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    await asyncio.wait_for(launch.settled.wait(), timeout=10)
    assert launch.error is not None
    # The claim is released just after the failure is recorded.
    await poll_until_async(
        lambda: (
            (failed := env.conversations.get_conversation(session_id)) is not None
            and (failed.host_id, failed.runner_id) == (None, None)
            and (
                factory_providers not in ("saved-forbidden", "inactive-project")
                or failed.labels.get(STARTUP_LABEL) == "failed"
            )
        )
    )
    assert env.recording.allocations == []

    env.recording.selection_error = None
    if factory_providers == "saved-forbidden":
        # Guards saved-provider admission; missed because the allowlist stayed fixed on retry.
        env.app.state.sandbox_config = dataclasses.replace(
            deployment, factory_allowed_providers=("provider-b",)
        )
        before = env.persisted()
        before_session = env.conversations.get_conversation(session_id)
        response = await env.client.post(f"/v1/sessions/{session_id}/managed-host", json={})
        assert response.status_code == 400, response.text
        assert "isn't allowed for Factory projects" in response.text
        assert env.conversations.get_conversation(session_id) == before_session
        assert env.persisted() == before
        assert env.recording.allocations == []
        return
    if factory_providers == "inactive-project":
        # A session outside an active Factory project keeps the default-provider mismatch.
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=_OWNER, changes={"enabled": False}
        )
        before = env.persisted()
        before_session = env.conversations.get_conversation(session_id)
        response = await env.client.post(f"/v1/sessions/{session_id}/managed-host", json={})
        assert response.status_code == 400, response.text
        assert "already has a sandbox profile" in response.text
        assert env.conversations.get_conversation(session_id) == before_session
        assert env.persisted() == before
        assert env.recording.allocations == []
        return
    if factory_providers:
        assert env.catalog.get_session_snapshot(session_id)["provider"] == "provider-a"
        conflict = await _attach(env, session_id, sandbox_provider="provider-b")
        assert conflict.status_code == 400, conflict.text
        assert "already has a sandbox profile" in conflict.text
        monkeypatch.setattr(_ProviderLauncher, "provision", provision)
        retry = await env.client.post(f"/v1/sessions/{session_id}/managed-host", json={})
    else:
        retry = await _attach(env, session_id)

    assert retry.status_code == 202, retry.text
    launch = env.app.state.managed_launches.get(session_id)
    if launch is not None:
        await asyncio.wait_for(launch.settled.wait(), timeout=10)
        assert launch.error is None, launch.error
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None and conversation.host_id is not None
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None and snapshot["id"] == "build"
    assert env.recording.allocations == [_PROVIDER_CONFIG]


async def test_hostless_session_attaches_with_a_chosen_profile(env):
    """An imported session takes the profile its owner picks when it first gets a sandbox."""
    session_id = await _hostless_session(env)
    # With no default profile configured, an attach that names none can't start.
    unchosen = await _attach(env, session_id)
    assert unchosen.status_code == 202, unchosen.text
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    await asyncio.wait_for(launch.settled.wait(), timeout=10)
    assert launch.error is not None and "Choose a sandbox profile" in launch.error
    await poll_until_async(
        lambda: (
            (failed := env.conversations.get_conversation(session_id)) is not None
            and (failed.host_id, failed.runner_id) == (None, None)
        )
    )

    response, launch = await _attach_and_join(
        env,
        session_id,
        sandbox_profile_id="build",
        sandbox_profile_revision=_PROVIDER_PROFILE.revision,
    )

    assert response.status_code == 202, response.text
    assert launch is not None
    await asyncio.wait_for(launch.settled.wait(), timeout=10)
    assert launch.error is None, launch.error
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None and conversation.host_id is not None
    assert not is_move_claim(conversation.runner_id)
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None
    assert (snapshot["id"], snapshot["revision"]) == ("build", _PROVIDER_PROFILE.revision)
    assert env.recording.allocations == [_PROVIDER_CONFIG]
    info = await env.client.get("/v1/info")
    assert info.json().get("managed_host_sandbox_profile") is True


async def test_attach_that_fails_to_start_leaves_the_profile_unchosen(env, monkeypatch):
    """A profile is saved for good, so an attach refused before its launch must not save one."""
    session_id = await _hostless_session(env)
    set_labels = env.conversations.set_labels

    def launch_registration_fails(conversation_id: str, labels: dict[str, str], **kwargs: Any):
        # The launch's own startup write, made while it is being scheduled.
        if labels == {STARTUP_LABEL: "pending"}:
            raise RuntimeError("Database call failed")
        return set_labels(conversation_id, labels, **kwargs)

    monkeypatch.setattr(env.conversations, "set_labels", launch_registration_fails)
    with pytest.raises(RuntimeError, match="Database call failed"):
        await _attach(env, session_id, sandbox_profile_id="build")
    monkeypatch.setattr(env.conversations, "set_labels", set_labels)

    assert env.catalog.get_session_snapshot(session_id) is None
    refused = env.conversations.get_conversation(session_id)
    assert refused is not None and (refused.host_id, refused.runner_id) == (None, None)
    assert env.recording.allocations == []

    retry, launch = await _attach_and_join(env, session_id, sandbox_profile_id="build")

    assert retry.status_code == 202, retry.text
    assert launch is not None
    await asyncio.wait_for(launch.settled.wait(), timeout=10)
    assert launch.error is None, launch.error
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None and snapshot["id"] == "build"
    assert env.recording.allocations == [_PROVIDER_CONFIG]


@pytest.mark.parametrize(
    "reason",
    ["has a host", "saved profile differs", "revision changed", "saved revision differs"],
)
async def test_attach_refuses_a_profile_the_session_cannot_take(env, reason):
    session_id = await _hostless_session(env)
    profile = {"sandbox_profile_id": "build"}
    if reason == "has a host":
        host_id = "0123456789abcdef0123456789abcdef"
        env.hosts.upsert_on_connect(host_id, "laptop", _OWNER)
        env.conversations.set_host_id(session_id, host_id, "/repo")
    elif reason == "saved profile differs":
        env.catalog.bind_session(session_id, env.profile)
        profile = {"sandbox_profile_id": "other"}
    elif reason == "saved revision differs":
        env.catalog.bind_session(session_id, env.profile)
        profile = {"sandbox_profile_id": "build", "sandbox_profile_revision": "release/2026.09+1"}
    else:
        profile["sandbox_profile_revision"] = "release/2026.09+1"
    before = env.conversations.get_conversation(session_id)
    saved_before = env.catalog.get_session_snapshot(session_id)

    response = await _attach(env, session_id, **profile)

    conflict = reason in ("revision changed", "saved revision differs")
    assert response.status_code == (409 if conflict else 400), response.text
    assert env.conversations.get_conversation(session_id) == before
    assert env.catalog.get_session_snapshot(session_id) == saved_before
    assert env.app.state.managed_launches.get(session_id) is None
    assert env.recording.allocations == []


async def test_attach_refuses_a_provider_other_than_the_saved_profile_s(env):
    session_id = await _hostless_session(env)
    env.catalog.bind_session(session_id, env.profile)
    before = env.conversations.get_conversation(session_id)

    response = await _attach(env, session_id, sandbox_provider="modal")

    assert response.status_code == 400, response.text
    assert "already has a sandbox profile" in response.json()["error"]["message"]
    assert env.conversations.get_conversation(session_id) == before
    assert env.recording.allocations == []


async def test_profiled_bind_honors_the_launch_claim(env):
    """The profiled bind refuses a session whose runner is no longer the launch's claim."""
    from omnigent.server.managed_hosts import new_move_claim

    session_id = await _hostless_session(env)
    claim = new_move_claim()
    env.conversations.replace_runner_id(session_id, claim)
    host_id = "0123456789abcdef0123456789abcdef"
    env.hosts.upsert_on_connect(host_id, "profile-host", _OWNER)

    with pytest.raises(ValueError, match="binding changed"):
        env.conversations.bind_profiled_host(
            session_id, host_id, "/workspace", env.profile, expected_runner_id=new_move_claim()
        )
    unchanged = env.conversations.get_conversation(session_id)
    assert unchanged is not None and unchanged.host_id is None

    env.conversations.bind_profiled_host(
        session_id, host_id, "/workspace", env.profile, expected_runner_id=claim
    )
    bound = env.conversations.get_conversation(session_id)
    assert bound is not None and (bound.host_id, bound.runner_id) == (host_id, claim)


async def test_profiled_bind_keeps_a_host_the_session_already_has(env):
    """A launch's claim never replaces another host's binding, even a missing one."""
    from omnigent.server.managed_hosts import new_move_claim

    session_id = await _hostless_session(env)
    missing_host = "fedcba9876543210fedcba9876543210"
    env.conversations.set_host_id(session_id, missing_host, "/elsewhere")
    claim = new_move_claim()
    env.conversations.replace_runner_id(session_id, claim)
    host_id = "0123456789abcdef0123456789abcdef"
    env.hosts.upsert_on_connect(host_id, "profile-host", _OWNER)

    with pytest.raises(ValueError, match="binding changed"):
        env.conversations.bind_profiled_host(
            session_id, host_id, "/workspace", env.profile, expected_runner_id=claim
        )
    unchanged = env.conversations.get_conversation(session_id)
    assert unchanged is not None and unchanged.host_id == missing_host


async def test_profile_list_reports_the_default_for_preselection(env):
    response = await env.client.get("/v1/sandbox-profiles", params={"provider": env.provider})
    assert response.status_code == 200, response.text
    assert response.json()["default_profile_ids"] == {}
    _with_default_profile(env, "build")
    response = await env.client.get("/v1/sandbox-profiles", params={"provider": env.provider})
    assert response.json()["default_profile_ids"] == {env.provider: "build"}


async def test_default_profile_is_authorized_like_an_explicit_selection(env):
    _with_default_profile(env, "build")
    env.recording.allowed_users = set()
    response = await env.create("json")
    assert response.status_code == 403, response.text
    assert env.recording.allocations == []


async def _first_continue_fire(env: _Env, db_uri: str) -> tuple[FireDeps, Any, str, str]:
    """Fire a new continue automation once; return its deps, task, session, and host."""
    deps, task, session_id, host_id = await _new_continue_automation(env, db_uri)
    launch = await _fire_session(env, deps, task, session_id, host_id)
    assert launch.error is None, launch.error
    return deps, task, session_id, host_id


async def _new_continue_automation(env: _Env, db_uri: str) -> tuple[FireDeps, Any, str, str]:
    """Create a continue automation and its first session; return its deps, task, session,
    and the host its runs continue on."""
    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    deps = FireDeps(
        scheduled_task_store=schedules,
        agent_store=env.app.state.agent_store,
        conversation_store=env.conversations,
        permission_store=None,
        host_store=env.hosts,
        host_registry=None,
        sandbox_config=env.app.state.sandbox_config,
        managed_launches=env.app.state.managed_launches,
        app_state=env.app.state,
    )
    task = schedules.create(
        scheduled_task_id=str(uuid.uuid4()),
        name="Profile automation",
        prompt="Check the repository",
        rrule="FREQ=HOURLY",
        timezone="UTC",
        user_id=_OWNER,
        agent_id=env.agent_id,
        execution_target="managed_sandbox",
        session_mode="continue",
    )
    env.conversations.set_labels(session_id, _session_labels(task))
    return deps, task, session_id, continued_sandbox_host_id(task.id, task.workspace_id)


async def _fire_session(env: _Env, deps: FireDeps, task: Any, session_id: str, host_id: str):
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None
    launching = _make_managed_sandbox_start(deps)(
        conversation, task, host_id, _STAGED_LAUNCH_ERRORS
    )
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    await asyncio.wait_for(launching, timeout=10)
    return launch


@pytest.mark.parametrize(
    ("env", "reset"),
    [
        ("provider", "repo-change"),
        ("controller", "repo-change"),
        ("controller", "deleted-session"),
        ("provider", "revoked"),
        ("controller", "revoked"),
    ],
    indirect=["env"],
)
async def test_scheduled_sandbox_preserves_its_default_profile_after_reset(env, reset, db_uri):
    _with_default_profile(env, "build")
    deps, task, session_id, host_id = await _first_continue_fire(env, db_uri)
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None and snapshot["id"] == "build"
    assert env.recording.allocations == [_PROVIDER_CONFIG]

    # A changed default must not replace the continued host's accepted profile.
    _with_default_profile(env, "other-default")
    deps = dataclasses.replace(deps, sandbox_config=env.app.state.sandbox_config)
    task = dataclasses.replace(
        task,
        last_run_conversation_id=session_id,
        workspace=None
        if reset == "deleted-session"
        else "https://example.test/org/another-repo.git",
    )
    if reset == "deleted-session":
        await env.conversations.delete_conversation(session_id)
    if reset == "revoked":
        env.recording.allowed_users.clear()
    assert await _continued_host_binding(deps, task) is None

    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    replacement_id = response.json()["id"]
    replacement = env.conversations.get_conversation(replacement_id)
    assert replacement is not None and replacement.host_id is None
    launch = await _fire_session(env, deps, task, replacement_id, host_id)
    if reset == "revoked":
        assert launch.error is not None
        assert "access denied" in launch.error.lower()
        assert env.catalog.get_session_snapshot(replacement_id) is None
        assert env.conversations.get_conversation(replacement_id).host_id is None
        assert env.recording.allocations == [_PROVIDER_CONFIG]
    else:
        assert launch.error is None, launch.error
        assert env.catalog.get_session_snapshot(replacement_id) == snapshot
        assert env.conversations.get_conversation(replacement_id).host_id == host_id
        assert env.recording.allocations == [_PROVIDER_CONFIG, _PROVIDER_CONFIG]


async def test_scheduled_reset_after_its_sessions_are_deleted_takes_the_default(env, db_uri):
    # The default provider cannot report a sandbox's profile, so the host's only
    # record is the session the owner deletes.
    _with_default_profile(env, "build")
    deps, task, session_id, host_id = await _first_continue_fire(env, db_uri)
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None and snapshot["id"] == "build"
    await env.conversations.delete_conversation(session_id)
    assert env.catalog.get_host_snapshot(host_id) is None

    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    replacement_id = response.json()["id"]
    task = dataclasses.replace(task, last_run_conversation_id=session_id)
    launch = await _fire_session(env, deps, task, replacement_id, host_id)

    assert launch.error is None, launch.error
    assert env.catalog.get_session_snapshot(replacement_id) == snapshot
    assert env.conversations.get_conversation(replacement_id).host_id == host_id
    assert env.catalog.get_host_snapshot(host_id) == snapshot
    assert env.recording.allocations == [_PROVIDER_CONFIG, _PROVIDER_CONFIG]


@pytest.mark.parametrize("source", ["create", "scheduled"])
async def test_shutdown_hands_a_profiled_launch_to_the_host_it_started(
    env, monkeypatch, db_uri, source
):
    """A launch shutdown cancels after its host started binds the session with its profile."""
    from omnigent.server.routes.sessions import cancel_managed_launch_tasks

    # The host starts but doesn't connect before the server shuts down.
    monkeypatch.setattr(_Launcher, "_register", lambda self, invocation: None)
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_HOST_ONLINE_TIMEOUT_S", 10)
    _with_default_profile(env, "build")
    if source == "create":
        response = await env.create("json")
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
    else:
        deps, task, session_id, host_id = await _new_continue_automation(env, db_uri)
        deps = dataclasses.replace(deps, startup_inputs=env.app.state.startup_inputs)
        conversation = env.conversations.get_conversation(session_id)
        assert conversation is not None
        _make_managed_sandbox_start(deps)(conversation, task, host_id, _STAGED_LAUNCH_ERRORS)
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    await poll_until_async(lambda: launch.handoff_host is not None)

    await asyncio.wait_for(cancel_managed_launch_tasks(), timeout=10)

    assert launch.handoff_host is not None
    host_id = launch.handoff_host.host_id
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None and conversation.host_id == host_id
    assert conversation.labels.get(STARTUP_LABEL) != "failed"
    snapshot = env.catalog.get_session_snapshot(session_id)
    assert snapshot is not None and snapshot["id"] == "build"
    assert env.catalog.get_host_snapshot(host_id) == snapshot


async def test_fire_failing_before_its_launch_settles_the_launch(env, monkeypatch, db_uri):
    """A fire whose host read fails before the runner launch settles its launch as failed.

    Nothing else settles the tracker entry on that path, so a waiting message would block
    on a launch that can no longer finish.
    """
    deps, task, session_id, host_id = await _new_continue_automation(env, db_uri)
    published: list[tuple[Any, ...]] = []
    real_publish = sessions_routes._publish_sandbox_status

    def recording_publish(*args: Any, **kwargs: Any) -> None:
        published.append(args)
        real_publish(*args, **kwargs)

    def unreadable_host(_host_id: str) -> None:
        raise RuntimeError("host store unavailable")

    monkeypatch.setattr(sessions_routes, "_publish_sandbox_status", recording_publish)
    monkeypatch.setattr(env.hosts, "get_host", unreadable_host)
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None
    launching = _make_managed_sandbox_start(deps)(
        conversation, task, host_id, _STAGED_LAUNCH_ERRORS
    )
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    with pytest.raises(RuntimeError, match="host store unavailable"):
        await asyncio.wait_for(launching, timeout=10)

    assert launch.settled.is_set()
    assert launch.error == "managed sandbox failed to launch: host store unavailable"
    assert any(args[1] == "failed" for args in published)


async def test_registration_timeout_retries_a_run_whose_host_started(env, monkeypatch, db_uri):
    """
    A scheduled run whose started host misses its registration window is retried.

    Only server shutdown hands a launch to the host it started. The run's own timeout
    cancels the launch too, and a session bound to that host would look like its prompt
    may have been delivered, so the run would not be retried.
    """
    # The host starts but doesn't register within the run's window.
    monkeypatch.setattr(_Launcher, "_register", lambda self, invocation: None)
    monkeypatch.setattr("omnigent.server.managed_hosts.MANAGED_HOST_ONLINE_TIMEOUT_S", 10)
    _with_default_profile(env, "build")
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    schedules.configure_dispatch(True)
    created = schedules.create(
        scheduled_task_id=str(uuid.uuid4()),
        name="Profile automation",
        prompt="Check the repository",
        rrule="FREQ=HOURLY",
        timezone="UTC",
        user_id=_OWNER,
        agent_id=env.agent_id,
        execution_target="managed_sandbox",
        max_retries=1,
    )
    task = schedules.get(created.id)
    assert task is not None and task.next_run_at is not None
    due = task.next_run_at
    run = schedules.claim_scheduled_run(
        task,
        now=due,
        next_run_at=due + 3600,
        host_id=occurrence_host_id(task, scheduled_trigger_key(due)),
        lease_seconds=60,
    )
    assert run is not None
    deps = FireDeps(
        scheduled_task_store=schedules,
        agent_store=env.app.state.agent_store,
        conversation_store=env.conversations,
        permission_store=None,
        host_store=env.hosts,
        host_registry=None,
        sandbox_config=env.app.state.sandbox_config,
        managed_launches=env.app.state.managed_launches,
        startup_inputs=env.app.state.startup_inputs,
        app_state=env.app.state,
    )

    await asyncio.wait_for(
        ClaimedRunExecutor(deps, registration_timeout_s=0.5).fire(
            task, StartupLease(schedules, run, now=lambda: due, lease_seconds=60)
        ),
        timeout=10,
    )

    runs = {each.id: each for each in schedules.list_runs(task.id)[0]}
    failed = runs.pop(run.id)
    assert (failed.status, failed.error_code) == ("failed", "sandbox_registration_timeout")
    assert [retry.status for retry in runs.values()] == ["scheduled"]
    assert failed.conversation_id is not None
    session = env.conversations.get_conversation(failed.conversation_id)
    assert session is not None and session.host_id is None


@pytest.mark.parametrize("mode", ["profile", "ordinary", "flag-off", "legacy-managed"])
@pytest.mark.parametrize("launch_fails", [False, True])
async def test_daemon_clear_then_launch_recovers_offline_runner(
    env, monkeypatch, mode, launch_fails
):
    from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame

    if mode == "profile":
        session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        host_id = env.conversations.get_conversation(session_id).host_id
    else:
        if mode == "flag-off":
            env.app.state.sandbox_profiles = None
        host_id = uuid.uuid4().hex
        if mode == "legacy-managed":
            env.hosts.register_managed_host(
                host_id=host_id,
                name="legacy-host",
                user_id=_OWNER,
                token="legacy-token",
                provider=env.provider,
                sandbox_id="legacy-sandbox",
                token_expires_at=2_000_000_000,
            )
        env.hosts.upsert_on_connect(host_id, "ordinary-host", _OWNER)
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        env.conversations.set_host_id(session_id, host_id, "/workspace")
        monkeypatch.setattr(
            env.conversations,
            "bind_profiled_host",
            Mock(side_effect=AssertionError("Ordinary recovery must use the legacy binding")),
        )
    env.conversations.replace_runner_id(session_id, "offline-runner")
    registry = env.app.state.profile_test_hosts
    registry.register(
        host_id=host_id,
        ws=AsyncMock(),
        owner=_OWNER,
        hello=HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="host"),
    )

    async def valid_workspace(**kwargs):
        return kwargs["workspace"]

    frames = []

    def launch(conn, raw):
        frame = decode_host_frame(raw)
        assert isinstance(frame, HostLaunchRunnerFrame)
        frames.append(frame)
        conn.pending_launches[frame.request_id].set_result(
            {"status": "failed", "error": "spawn failed"}
            if launch_fails
            else {"status": "started"}
        )

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace", valid_workspace
    )
    monkeypatch.setattr(registry, "send_text", launch)
    cleared = await env.client.patch(f"/v1/sessions/{session_id}", json={"runner_id": ""})
    assert cleared.status_code == (400 if mode == "profile" else 200), cleared.text
    response = await env.client.post(
        f"/v1/hosts/{host_id}/runners",
        json={"session_id": session_id, "workspace": "/workspace"},
    )
    assert response.status_code == (502 if launch_fails else 200), response.text
    [frame] = frames
    assert frame.superseded_runner_ids == (("offline-runner",) if mode == "profile" else ())
    current = env.conversations.get_conversation(session_id)
    if launch_fails:
        assert current.runner_id == ("offline-runner" if mode == "profile" else None)
        assert current.host_id == (host_id if mode in {"profile", "legacy-managed"} else None)
    else:
        assert current.runner_id == response.json()["runner_id"] != "offline-runner"
        assert current.host_id == host_id
    assert env.app.state.sandbox_profiles is None or env.catalog.get_session_snapshot(
        session_id
    ) == (env.profile if mode == "profile" else None)
    if launch_fails and mode == "legacy-managed":
        launch_fails = False
        retry = await env.client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": session_id, "workspace": "/workspace"},
        )
        assert retry.status_code == 200, retry.text
        current = env.conversations.get_conversation(session_id)
        assert current.host_id == host_id and current.runner_id == retry.json()["runner_id"]
        assert env.catalog.get_session_snapshot(session_id) is None


@pytest.mark.parametrize("race", ["local-live", "fresh-heartbeat", "new-binding"])
async def test_profile_runner_replacement_rejects_live_or_changed_binding(env, monkeypatch, race):
    from omnigent.db.utils import now_epoch

    session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.conversations.replace_runner_id(session_id, "old-runner")
    before = env.conversations.get_profile_host_binding(session_id)
    registry = env.app.state.profile_test_hosts
    registry.register(
        host_id=before.host_id,
        ws=AsyncMock(),
        owner=_OWNER,
        hello=HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="host"),
    )
    if race == "local-live":
        env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
        register_test_runner(env.app, "old-runner", harnesses=["codex"], owner=_OWNER)
    else:
        bind = env.conversations.bind_profiled_host

        def raced_binding(*args, **kwargs):
            if kwargs.get("runner_id") is not None:
                if race == "fresh-heartbeat":
                    env.conversations.touch_runner_liveness(["old-runner"], now=now_epoch())
                else:
                    env.conversations.replace_runner_id(session_id, "concurrent-runner")
            return bind(*args, **kwargs)

        monkeypatch.setattr(env.conversations, "bind_profiled_host", raced_binding)

    async def valid_workspace(**kwargs):
        return kwargs["workspace"]

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace", valid_workspace
    )
    send = Mock(side_effect=AssertionError("No launch after stale/live binding rejection"))
    monkeypatch.setattr(registry, "send_text", send)
    response = await env.client.post(
        f"/v1/hosts/{before.host_id}/runners",
        json={"session_id": session_id, "workspace": "/workspace"},
    )
    assert response.status_code == 409, response.text
    expected = (
        dataclasses.replace(before, runner_id="concurrent-runner")
        if race == "new-binding"
        else before
    )
    assert env.conversations.get_profile_host_binding(session_id) == expected
    send.assert_not_called()


@pytest.mark.parametrize("conflicting_host", [False, True])
async def test_ordinary_runner_replacement_with_large_history_in_mixed_deployment(
    env, monkeypatch, conflicting_host
):
    from sqlalchemy import insert

    from omnigent.db.db_models import SqlConversationMetadata

    host_id = uuid.uuid4().hex
    env.hosts.upsert_on_connect(host_id, "ordinary-host", _OWNER)
    runner_id = "ordinary-runner"
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, runner_id, harnesses=["codex"], owner=_OWNER)
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
    rows = [
        {
            "id": f"{index:032x}",
            "host_id": host_id,
            "workspace": "/workspace",
            "runner_id": runner_id,
        }
        for index in range(1, 202)
    ]
    if conflicting_host:
        rows.append({**rows[0], "id": "f" * 32, "host_id": uuid.uuid4().hex})
    with env.conversations._session_immediate("seed_large_runner_history") as transaction:
        transaction.execute(insert(SqlConversationMetadata), rows)
    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    env.recording.allowed_users.clear()
    response = await env.client.patch(f"/v1/sessions/{session_id}", json={"runner_id": runner_id})
    assert response.status_code == (400 if conflicting_host else 200), response.text
    if conflicting_host:
        assert "multiple hosts" in response.text
    assert env.conversations.get_conversation(session_id).runner_id == (
        None if conflicting_host else runner_id
    )
    assert env.catalog.get_session_snapshot(session_id) is None
    assert env.recording.selections == []


@pytest.mark.parametrize("env", ["controller"], indirect=True)
async def test_missing_sandbox_uses_bound_reference_with_large_host_history(env, monkeypatch):
    from sqlalchemy import insert

    from omnigent.db.db_models import SqlConversationMetadata

    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    host_id = env.conversations.get_conversation(source_id).host_id
    with env.conversations._session_immediate("seed_large_host_history") as transaction:
        transaction.execute(
            insert(SqlConversationMetadata),
            [
                {"id": uuid.uuid4().hex, "host_id": host_id, "workspace": "/workspace"}
                for _ in range(250)
            ],
        )
    monkeypatch.setattr(
        env.conversations,
        "list_host_conversation_ids",
        Mock(side_effect=AssertionError("Resume must use its known session reference")),
    )
    env.recording.gone = True
    await env.wake(source_id)
    launch = env.app.state.managed_launches.get(source_id)
    assert launch is None or launch.error is None
    assert env.catalog.get_session_snapshot(source_id) == env.profile
    assert len(env.recording.allocations) == 2


@pytest.mark.parametrize(
    ("factory_restricted", "transport"),
    [
        (False, "json"),
        (False, "multipart"),
        (True, "json"),
        (True, "multipart"),
        ("fresh", "json"),
    ],
    ids=["unset-json", "unset-multipart", "tightened-json", "tightened-multipart", "fresh-json"],
)
async def test_explicit_managed_child_inherits_profile_and_parent_binding(
    env, db_uri, monkeypatch, transport, factory_restricted
):
    project_fields = {}
    if factory_restricted:
        # Guards shared-runner children; missed because provider policy stayed unchanged.
        from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
        from omnigent.server.feature_flags import Feature, FeatureFlags
        from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

        project_id = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(project_id, "Child project", _OWNER)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=_OWNER, changes={"enabled": True}
        )
        env.app.state.feature_flags = FeatureFlags(
            frozenset({Feature.FACTORY, Feature.SANDBOX_PROFILES})
        )
        env.app.state.sandbox_config = dataclasses.replace(
            env.app.state.sandbox_config, factory_allowed_providers=(env.provider,)
        )
        project_fields = {"project_id": project_id}
    if factory_restricted == "fresh":
        # Guards fresh-child admission; missed because implicit parenting also skipped selection.
        base = env.app.state.sandbox_config.default

        def launcher(provider):
            instance = base.launcher_factory()
            instance.provider = provider
            return instance

        deployment = dataclasses.replace(
            env.app.state.sandbox_config,
            configs=tuple(
                dataclasses.replace(
                    base,
                    provider=provider,
                    default_profile_id="build",
                    launcher_factory=lambda provider=provider: launcher(provider),
                )
                for provider in ("provider-b", "provider-a")
            ),
            factory_allowed_providers=("provider-a",),
        )
        env.app.state.sandbox_config = deployment
        env.app.state.sandbox_profiles = SandboxProfileCatalog(
            env.conversations, deployment, env.hosts
        )
        parent = await env.client.post(
            "/v1/sessions", json={"agent_id": env.agent_id, **project_fields}
        )
        assert parent.status_code == 201, parent.text
        parent_id = parent.json()["id"]
        assert env.conversations.get_conversation(parent_id).runner_id is None
        assert env.catalog.get_session_snapshot(parent_id) is None
        response = await env.client.post(
            "/v1/sessions",
            json={
                "agent_id": env.agent_id,
                "parent_session_id": parent_id,
                "host_type": "managed",
                **project_fields,
            },
        )
        child_id = await env.settled(response)
        child = env.conversations.get_conversation(child_id)
        assert env.hosts.get_host(child.host_id).sandbox_provider == "provider-a"
        assert env.catalog.get_session_snapshot(child_id)["provider"] == "provider-a"
        assert env.recording.allocations == [_PROVIDER_CONFIG]
        return
    parent_id = await env.settled(
        await env.create("json", sandbox_profile_id="build", **project_fields)
    )
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "parent-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(parent_id, "parent-runner")
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
    if factory_restricted:
        env.app.state.sandbox_config = dataclasses.replace(
            env.app.state.sandbox_config, factory_allowed_providers=()
        )
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    metadata = {
        "agent_id": env.agent_id,
        "parent_session_id": parent_id,
        "host_type": "managed",
        **project_fields,
    }
    if transport == "json":
        response = await env.client.post("/v1/sessions", json=metadata)
    else:
        response = await post_session_bundle(
            env.client.post,
            "/v1/sessions",
            build_agent_bundle(
                "profile-agent",
                executor={"type": "omnigent", "config": {"harness": "codex"}},
                include_llm=False,
            ),
            metadata={key: value for key, value in metadata.items() if key != "agent_id"},
        )
    assert response.status_code == 201, response.text
    child = env.conversations.get_conversation(
        response.json().get("id", response.json().get("session_id"))
    )
    parent = env.conversations.get_conversation(parent_id)
    assert child.parent_conversation_id == parent_id
    assert child.runner_id == parent.runner_id
    from omnigent.runner.routing import routing_host_id

    assert routing_host_id(child, env.conversations) == parent.host_id
    assert env.catalog.get_session_snapshot(child.id) == env.profile
    assert len(env.recording.allocations) == 1

    if factory_restricted:
        before = env.conversations.get_conversation(child.id)
        response = await env.client.post(
            "/v1/sessions", json={**metadata, "sandbox_provider": env.provider}
        )
        assert response.status_code == 400, response.text
        assert "isn't allowed for Factory projects" in response.text
        assert env.conversations.get_conversation(child.id) == before
        assert len(env.recording.allocations) == 1


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_cancelled_child_is_undone_after_its_profile_binds(env, monkeypatch, transport):
    """A child cancelled while binding its inherited profile is undone once the binding lands.

    The binding's thread outlives the cancelled await; deleting first would leave its
    profile labels behind on a database that doesn't serialize the two.
    """
    from omnigent.db.db_models import SqlConversationLabel

    parent_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "parent-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(parent_id, "parent-runner")
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
    binding, landed, deleted = threading.Event(), threading.Event(), threading.Event()
    bound: list[str] = []
    profiles = env.app.state.sandbox_profiles
    bind = profiles.bind_session
    delete = env.conversations.delete_conversation

    def held_bind(session_id: str, snapshot: Any) -> Any:
        if session_id != parent_id:
            bound.append(session_id)
            binding.set()
            assert landed.wait(5)
        return bind(session_id, snapshot)

    async def noted_delete(*args: Any, **kwargs: Any) -> Any:
        result = await delete(*args, **kwargs)
        deleted.set()
        return result

    monkeypatch.setattr(profiles, "bind_session", held_bind)
    monkeypatch.setattr(env.conversations, "delete_conversation", noted_delete)
    request = asyncio.create_task(
        env.create(transport, parent_session_id=parent_id, host_type="managed")
    )
    try:
        assert await asyncio.to_thread(binding.wait, 5)
        request.cancel()
        # The binding has to land first, so nothing is deleted while it is held.
        assert not await asyncio.to_thread(deleted.wait, 1)
        landed.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        landed.set()
    [child_id] = bound
    assert env.conversations.get_conversation(child_id) is None
    with env.conversations._conv_session_immediate("count_child_labels") as transaction:
        labels = (
            transaction.query(SqlConversationLabel).filter_by(conversation_id=child_id).count()
        )
    assert labels == 0


@pytest.mark.parametrize("wake", [False, True])
async def test_foreign_saved_identity_is_rejected_before_credentials_or_provider(
    env, monkeypatch, wake
):
    from omnigent.db.db_models import SqlConversationLabel, current_workspace_id
    from omnigent.server import sandbox_profiles

    session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    with env.conversations._conv_session_immediate("seed_legacy_foreign_identity") as transaction:
        row = transaction.get(
            SqlConversationLabel, (current_workspace_id(), session_id, "sandbox_profile:user_id")
        )
        row.value = _OTHER_USER
    credential_lookup = Mock(side_effect=AssertionError("Must reject before owner credentials"))
    monkeypatch.setattr(sandbox_profiles, "build_owner_launcher", credential_lookup)
    env.recording.selections.clear()
    if wake:
        await env.wake(session_id)
    else:
        env.app.state.managed_launches.begin(session_id)
        await _run_managed_launch(
            session_id=session_id,
            owner=_OWNER,
            sandbox_config=env.app.state.sandbox_config,
            repos=[],
            tracker=env.app.state.managed_launches,
            conversation_store=env.conversations,
            host_store=env.hosts,
            host_registry=None,
            tunnel_registry=None,
            sandbox_profiles=env.catalog,
        )
    assert "identity mismatch" in env.app.state.managed_launches.get(session_id).error
    credential_lookup.assert_not_called()
    assert env.recording.selections == []
    assert len(env.recording.allocations) == 1


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("legacy_key", ["sandbox_profile:team", "sandbox_profile:id"])
async def test_malformed_legacy_profile_labels_remain_readable(env, enabled, legacy_key):
    from omnigent.db.db_models import SqlConversationLabel

    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    with env.conversations._conv_session_immediate("seed_legacy_profile_label") as transaction:
        transaction.add(
            SqlConversationLabel(
                conversation_id=session_id, key=legacy_key, value="build", updated_at=0
            )
        )
    if not enabled:
        env.app.state.sandbox_profiles = None
    response = await env.client.get(f"/v1/sessions/{session_id}")
    assert response.status_code == 200, response.text
    assert response.json()["sandbox_profile"] is None
    assert env.recording.selections == []
    if enabled:
        if legacy_key == "sandbox_profile:id":
            with pytest.raises(HTTPException, match="Incomplete saved sandbox profile"):
                env.catalog.get_session_snapshot(session_id)
        else:
            assert env.catalog.get_session_snapshot(session_id) is None


@pytest.mark.parametrize("transport", ["json", "multipart"])
@pytest.mark.parametrize("concurrent_rebind", [False, True])
async def test_caller_host_create_clears_runner_when_post_bind_profile_check_fails(
    env, monkeypatch, transport, concurrent_rebind
):
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    host_id = env.conversations.get_conversation(source_id).host_id
    registry = env.app.state.profile_test_hosts
    env.app.state.host_registry = registry
    registry.register(
        host_id=host_id,
        ws=AsyncMock(),
        owner=_OWNER,
        hello=HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="profile-host"),
    )

    async def valid_workspace(**kwargs):
        return kwargs["workspace"]

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace", valid_workspace
    )
    require_host = env.catalog.require_session_host
    failed_sessions = []

    def reject_after_bind(session_id, host_id, **kwargs):
        if env.conversations.get_conversation(session_id).runner_id:
            failed_sessions.append(session_id)
            if concurrent_rebind:
                env.conversations.replace_runner_id(session_id, "replacement-runner")
            raise HTTPException(status_code=403, detail="Profile access revoked after runner bind")
        return require_host(session_id, host_id, **kwargs)

    monkeypatch.setattr(env.catalog, "require_session_host", reject_after_bind)
    response = await env.create(
        transport,
        host_type="external",
        sandbox_provider=None,
        host_id=host_id,
        workspace="/workspace",
    )
    assert len(failed_sessions) == 1, response.text
    assert env.conversations.get_conversation(failed_sessions[0]).runner_id == (
        "replacement-runner" if concurrent_rebind else None
    )
    assert len(env.recording.allocations) == 1


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_profile_provider_with_flag_off_rejects_before_persistence(env, transport):
    env.app.state.sandbox_profiles = None
    before = env.persisted()
    response = await env.create(transport)
    assert response.status_code == 400, response.text
    assert "enable the sandbox_profiles feature" in response.text
    assert env.persisted() == before
    assert env.recording.allocations == []
    assert env.recording.selections == []


@pytest.mark.parametrize("transport", ["json", "multipart"])
@pytest.mark.parametrize("invalid", ["unknown", "stale", "disabled"])
async def test_rejected_selection_does_not_persist_or_allocate(
    env: _Env, transport: str, invalid: str
) -> None:
    profile_id = "unknown" if invalid == "unknown" else "build"
    revision = "stale-revision" if invalid == "stale" else env.profile["revision"]
    if invalid == "disabled":
        env.recording.allowed_users.clear()
    before = env.persisted()
    response = await env.create(
        transport, sandbox_profile_id=profile_id, sandbox_profile_revision=revision
    )
    assert response.status_code == (409 if invalid == "stale" else 403), response.text
    assert env.persisted() == before
    assert env.recording.allocations == []


@pytest.mark.parametrize("caller,outage", [(_OWNER, True), (_OTHER_USER, False)])
async def test_implicit_fork_can_launch_locally_without_provider_access(
    env, monkeypatch, caller, outage
):
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.client.headers["X-Forwarded-Email"] = caller
    env.recording.selections.clear()
    if outage:
        env.recording.selection_error = RuntimeError("private provider failure")
    else:
        assert caller not in env.recording.allowed_users
    response = await env.client.post(f"/v1/sessions/{source_id}/fork", json={})
    assert response.status_code == 201, response.text
    fork_id = response.json()["id"]
    assert env.catalog.get_session_snapshot(fork_id) is None

    host_id = uuid.uuid4().hex
    env.hosts.upsert_on_connect(host_id, "local-host", caller)
    registry = env.app.state.profile_test_hosts
    registry.register(
        host_id=host_id,
        ws=AsyncMock(),
        owner=caller,
        hello=HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="local-host"),
    )

    async def valid_workspace(**kwargs):
        return kwargs["workspace"]

    def successful_launch(conn, frame):
        [future] = conn.pending_launches.values()
        future.set_result({"status": "started"})

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace", valid_workspace
    )
    monkeypatch.setattr(registry, "send_text", successful_launch)
    response = await env.client.post(
        f"/v1/hosts/{host_id}/runners",
        json={"session_id": fork_id, "workspace": "/workspace"},
    )
    assert response.status_code == 200, response.text
    fork = env.conversations.get_conversation(fork_id)
    assert fork.host_id == host_id and fork.runner_id is not None
    assert env.catalog.get_session_snapshot(fork_id) is None
    assert env.catalog.get_session_snapshot(source_id) == env.profile
    assert env.recording.selections == []
    assert len(env.recording.allocations) == 1


@pytest.mark.parametrize("accepted_profile", [False, True])
@pytest.mark.parametrize(
    "failure", ["workspace", "rejection", "send", "timeout", "database", "commit"]
)
async def test_failed_host_launch_restores_profile_binding(
    env: _Env, monkeypatch: pytest.MonkeyPatch, accepted_profile: bool, failure: str
) -> None:
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    source = env.conversations.get_conversation(source_id)
    assert source is not None and source.host_id is not None
    host_id = source.host_id
    env.app.state.profile_test_hosts.register(
        host_id=host_id,
        ws=AsyncMock(),
        hello=HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="profile-host"),
        owner=_OWNER,
    )
    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    if accepted_profile:
        env.catalog.bind_session(session_id, env.profile)
    before = env.catalog.get_session_snapshot(session_id)

    async def invalid_workspace(**kwargs):
        if failure == "workspace":
            raise WorkspaceValidationError("The selected directory is unavailable")
        return kwargs["workspace"]

    registry = env.app.state.profile_test_hosts

    def send_launch(conn, frame):
        if failure == "send":
            raise ConnectionError("replaced")
        if failure != "timeout":
            [future] = conn.pending_launches.values()
            future.set_result(
                {
                    "status": "failed",
                    "error_code": "harness_not_configured",
                    "error": "not configured",
                }
            )

    monkeypatch.setattr(registry, "send_text", send_launch)
    monkeypatch.setattr("omnigent.server.routes.hosts.resolve_launch_timeout_s", lambda: 0.01)

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace", invalid_workspace
    )
    bind = env.conversations.bind_profiled_host

    def committed_then_failed(*args, **kwargs):
        if failure == "commit":
            bind(*args, **kwargs)
        raise RuntimeError("Database call failed")

    if failure in ("database", "commit"):
        monkeypatch.setattr(env.conversations, "bind_profiled_host", committed_then_failed)
        with pytest.raises(RuntimeError, match="Database call failed"):
            await env.client.post(
                f"/v1/hosts/{host_id}/runners",
                json={"session_id": session_id, "workspace": "/missing"},
            )
        monkeypatch.setattr(env.conversations, "bind_profiled_host", bind)
    else:
        response = await env.client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": session_id, "workspace": "/missing"},
        )
        assert (
            response.status_code
            == {"workspace": 400, "rejection": 412, "send": 409, "timeout": 504}[failure]
        ), response.text
    assert env.catalog.get_session_snapshot(session_id) == before
    assert env.catalog._store.get_session_host_id(session_id) is None
    assert env.catalog.get_host_snapshot(host_id) == env.profile
    session = env.conversations.get_conversation(session_id)
    assert session is not None and session.host_id is None
    assert session.runner_id is None

    replacement_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    replacement = env.conversations.get_conversation(replacement_id)
    assert replacement is not None and replacement.host_id is not None
    registry.register(
        host_id=replacement.host_id,
        ws=AsyncMock(),
        hello=HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="retry"),
        owner=_OWNER,
    )

    async def valid_workspace(**kwargs):
        return kwargs["workspace"]

    def successful_launch(conn, frame):
        [future] = conn.pending_launches.values()
        future.set_result({"status": "started"})

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace", valid_workspace
    )
    monkeypatch.setattr(registry, "send_text", successful_launch)
    response = await env.client.post(
        f"/v1/hosts/{replacement.host_id}/runners",
        json={"session_id": session_id, "workspace": "/retry"},
    )
    assert response.status_code == 200, response.text
    assert env.catalog.get_session_snapshot(session_id) == env.profile
    assert env.catalog._store.get_session_host_id(session_id) == replacement.host_id


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_scheduler_profile_database_failure_preserves_owned_session(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    attempted_sessions: list[str] = []
    announce = Mock()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._announce_session_added", announce
    )
    fault = RuntimeError("Profile storage is unavailable")

    def unavailable_database(session_id):
        attempted_sessions.append(session_id)
        raise fault

    monkeypatch.setattr(env.catalog, "get_session_snapshot", unavailable_database)
    observer = observe_activity()
    before = env.persisted()
    async with AsyncClient(
        transport=ASGITransport(app=env.app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-Forwarded-Email": _OWNER},
    ) as client:
        previous_client = env.client
        env.client = client
        try:
            response = await env.create(transport, sandbox_profile_id="build")
        finally:
            env.client = previous_client
    assert response.status_code == 500, response.text
    assert len(attempted_sessions) == 1
    session_id = attempted_sessions[0]
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None
    assert env.app.state.agent_store.get(conversation.agent_id) is not None
    assert env.app.state.managed_launches.get(session_id) is None
    announce.assert_called_once_with(_OWNER, session_id)
    assert env.persisted()[0] == sorted([*before[0], session_id])
    visible = await env.client.get(f"/v1/sessions/{session_id}")
    assert visible.status_code == 200, visible.text
    assert env.recording.allocations == []
    # The request failed, but the create stands, so it's logged with its session.
    (created,) = observer.logs
    assert created.name == "session.created"
    assert created.attributes.get("bundled", False) is (transport != "json")
    assert (created.session_id, created.http_status, created.error) == (session_id, None, fault)
    assert created.result is not None
    assert (created.result.id if transport == "json" else created.result.session_id) == session_id


async def test_saved_profile_database_failure_settles_initial_launch(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    env.catalog.bind_session(session_id, env.profile)

    def unavailable_database(session_id):
        raise RuntimeError("Profile storage is unavailable")

    monkeypatch.setattr(env.catalog, "get_session_snapshot", unavailable_database)
    env.app.state.managed_launches.begin(session_id)
    await _run_managed_launch(
        session_id=session_id,
        owner=_OWNER,
        sandbox_config=env.app.state.sandbox_config,
        repos=[],
        tracker=env.app.state.managed_launches,
        conversation_store=env.conversations,
        host_store=env.hosts,
        host_registry=None,
        tunnel_registry=None,
        sandbox_profiles=env.catalog,
    )
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    assert launch.settled.is_set()
    assert launch.error == "failed to load sandbox profile"
    assert env.recording.allocations == []


@pytest.mark.parametrize("commit_before_error", [False, True])
async def test_profile_host_binding_failure_settles_and_removes_fresh_sandbox(
    env: _Env, monkeypatch: pytest.MonkeyPatch, commit_before_error: bool
) -> None:
    bind_host = env.conversations.bind_profiled_host
    terminate = _Launcher.terminate
    attempted_hosts: list[str] = []

    def unavailable_database(session_id: str, host_id: str, *args: Any, **kwargs: Any) -> None:
        attempted_hosts.append(host_id)
        if commit_before_error:
            bind_host(session_id, host_id, *args, **kwargs)
        raise RuntimeError("Profile storage is unavailable")

    def terminate_after_rollback(launcher: _Launcher, sandbox_id: str) -> None:
        session = env.conversations.get_conversation(session_id)
        assert session is not None and session.host_id is None
        assert env.catalog._store.get_session_host_id(session_id) is None
        terminate(launcher, sandbox_id)

    monkeypatch.setattr(env.conversations, "bind_profiled_host", unavailable_database)
    monkeypatch.setattr(_Launcher, "terminate", terminate_after_rollback)
    response = await env.create("json", sandbox_profile_id="build")
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    await asyncio.wait_for(launch.settled.wait(), timeout=10)
    assert launch.error == "failed to bind managed host"
    session = env.conversations.get_conversation(session_id)
    assert session is not None and session.host_id is None
    assert session.runner_id is None and session.workspace is None
    assert env.catalog.get_session_snapshot(session_id) == env.profile
    assert env.catalog._store.get_session_host_id(session_id) is None
    [failed_host_id] = attempted_hosts
    assert env.hosts.get_host(failed_host_id) is None
    assert env.recording.terminations == ["profile-sandbox-1"]
    assert env.catalog.get_host_snapshot(failed_host_id) is None

    monkeypatch.setattr(env.conversations, "bind_profiled_host", bind_host)
    env.app.state.managed_launches.begin(session_id)
    await _run_managed_launch(
        session_id=session_id,
        owner=_OWNER,
        sandbox_config=env.app.state.sandbox_config,
        repos=[],
        tracker=env.app.state.managed_launches,
        conversation_store=env.conversations,
        host_store=env.hosts,
        host_registry=None,
        tunnel_registry=None,
        sandbox_profiles=env.catalog,
    )
    assert await env.settled(response) == session_id
    retried = env.conversations.get_conversation(session_id)
    assert retried is not None and retried.host_id != failed_host_id
    assert retried.host_id is not None and env.hosts.get_host(retried.host_id) is not None
    assert env.catalog._store.get_session_host_id(session_id) == retried.host_id
    assert env.catalog.get_session_snapshot(session_id) == env.profile
    assert env.recording.allocations == [_PROVIDER_CONFIG, _PROVIDER_CONFIG]


@pytest.mark.parametrize("commit_before_error", [False, True])
@pytest.mark.parametrize("relaunch", [False, True])
async def test_cancelled_profile_host_binding_drains_before_rollback(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    commit_before_error: bool,
    relaunch: bool,
) -> None:
    relaunch_host = None
    if relaunch:
        session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        source = env.conversations.get_conversation(session_id)
        assert source is not None and source.host_id is not None
        host_id = source.host_id
        relaunch_host = env.hosts.get_host(host_id)
        assert relaunch_host is not None
        env.hosts.set_offline(host_id)
    else:
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        env.catalog.bind_session(session_id, env.profile)
        host_id = uuid.uuid4().hex
    snapshot = env.catalog.get_session_snapshot(session_id)
    bind_started = threading.Event()
    release_bind = threading.Event()
    original_bind = env.conversations.bind_profiled_host

    def delayed_bind(*args: Any, **kwargs: Any) -> Any:
        if len(env.recording.allocations) < (2 if relaunch else 1):
            return original_bind(*args, **kwargs)
        bind_started.set()
        assert release_bind.wait(timeout=10)
        result = original_bind(*args, **kwargs)
        if commit_before_error:
            raise RuntimeError("Binding committed before storage failed")
        return result

    monkeypatch.setattr(env.conversations, "bind_profiled_host", delayed_bind)
    env.app.state.managed_launches.begin(session_id)
    task = asyncio.create_task(
        _run_managed_launch(
            session_id=session_id,
            owner=_OWNER,
            sandbox_config=env.app.state.sandbox_config,
            repos=[],
            tracker=env.app.state.managed_launches,
            conversation_store=env.conversations,
            host_store=env.hosts,
            host_registry=None,
            tunnel_registry=None,
            relaunch_host=relaunch_host,
            host_id=host_id,
            sandbox_profiles=env.catalog,
        )
    )
    try:
        assert await asyncio.to_thread(bind_started.wait, 10)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert env.hosts.get_host(host_id) is not None
        assert env.recording.terminations == (["profile-sandbox-1"] if relaunch else [])
    finally:
        release_bind.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)

    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    assert launch.settled.is_set() == commit_before_error
    assert launch.error == ("failed to bind managed host" if commit_before_error else None)
    if not commit_before_error:
        assert launch.bound.is_set()
    assert env.catalog.get_session_snapshot(session_id) == snapshot
    session = env.conversations.get_conversation(session_id)
    assert session is not None
    if relaunch or not commit_before_error:
        assert session.host_id == host_id
        assert env.catalog._store.get_session_host_id(session_id) == host_id
        host = env.hosts.get_host(host_id)
        assert host is not None
        assert host.sandbox_id == ("profile-sandbox-2" if relaunch else "profile-sandbox-1")
        assert env.recording.terminations == (["profile-sandbox-1"] if relaunch else [])
    else:
        assert session.host_id is None and session.workspace is None
        assert session.runner_id is None
        assert env.catalog._store.get_session_host_id(session_id) is None
        assert env.hosts.get_host(host_id) is None
        assert env.recording.terminations == ["profile-sandbox-1"]


@pytest.mark.parametrize("relaunch", [False, True])
async def test_profile_disabled_during_provisioning_settles_shared_admission_failure(
    env: _Env, monkeypatch: pytest.MonkeyPatch, relaunch: bool
) -> None:
    relaunch_host = None
    if relaunch:
        session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        source = env.conversations.get_conversation(session_id)
        assert source is not None and source.host_id is not None
        relaunch_host = env.hosts.get_host(source.host_id)
        assert relaunch_host is not None
        env.hosts.set_offline(source.host_id)
    else:
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        env.catalog.bind_session(session_id, env.profile)

    registry = env.app.state.profile_test_hosts
    register = _Launcher._register
    registered_hosts: list[str] = []
    selections_before_revoke: list[int] = []

    def register_then_disable(launcher: _Launcher, invocation: HostStartInvocation) -> None:
        register(launcher, invocation)
        registered_hosts.append(invocation.host_id)
        registry.register(
            host_id=invocation.host_id,
            ws=AsyncMock(),
            hello=HostHelloFrame(
                version="0.1.0-test", frame_protocol_version=1, name=invocation.host_name
            ),
            owner=_OWNER,
            registered_with_managed_token=True,
        )
        selections_before_revoke.append(len(env.recording.selections))
        env.recording.allowed_users.clear()

    monkeypatch.setattr(_Launcher, "_register", register_then_disable)
    env.app.state.managed_launches.begin(session_id)
    await _run_managed_launch(
        session_id=session_id,
        owner=_OWNER,
        sandbox_config=env.app.state.sandbox_config,
        repos=[],
        tracker=env.app.state.managed_launches,
        conversation_store=env.conversations,
        host_store=env.hosts,
        host_registry=registry,
        tunnel_registry=None,
        relaunch_host=relaunch_host,
        sandbox_profiles=env.catalog,
    )
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None and launch.settled.is_set()
    assert launch.error == "Sandbox profile access denied"
    assert len(env.recording.selections) == selections_before_revoke[0] + 1
    session = env.conversations.get_conversation(session_id)
    assert session is not None
    assert session.runner_id is None
    assert env.recording.allocations == [_PROVIDER_CONFIG] * (2 if relaunch else 1)
    assert env.recording.terminations == ["profile-sandbox-1"]
    assert len(registered_hosts) == 1
    host = env.hosts.get_host(registered_hosts[0])
    if relaunch:
        assert host is not None and relaunch_host is not None
        assert host.host_id == relaunch_host.host_id
        assert session.host_id == host.host_id
        assert host.sandbox_id == "profile-sandbox-2"
    else:
        assert host is None
        assert session.host_id is None


async def test_profiled_side_chat_can_bind_only_its_source_runner(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "source-runner", harnesses=["codex"], owner=_OWNER)
    register_test_runner(env.app, "other-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(source_id, "source-runner")

    async def no_runner_notification(*args, **kwargs):
        return None

    monkeypatch.setattr(sessions_routes, "_get_runner_client", no_runner_notification)
    response = await env.client.post(f"/v1/sessions/{source_id}/fork", json={"side_chat": True})
    assert response.status_code == 201, response.text
    side_id = response.json()["id"]
    assert env.catalog.get_session_snapshot(side_id) == env.profile
    response = await env.client.patch(
        f"/v1/sessions/{side_id}", json={"runner_id": "source-runner"}
    )
    assert response.status_code == 200, response.text
    side = env.conversations.get_conversation(side_id)
    assert side is not None
    assert side.runner_id == "source-runner" and side.host_id is None
    response = await env.client.patch(
        f"/v1/sessions/{side_id}", json={"runner_id": "other-runner"}
    )
    assert response.status_code == 400, response.text
    side = env.conversations.get_conversation(side_id)
    assert side is not None and side.runner_id == "source-runner"
    assert len(env.recording.allocations) == 1


@pytest.mark.parametrize("transport", ["json", "multipart"])
async def test_profile_acceptance_failure_rolls_back_session_and_preserves_reusable_upload(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    def profile_disabled_during_create(session_id, snapshot):
        raise HTTPException(status_code=409, detail="The profile was disabled during creation")

    monkeypatch.setattr(env.catalog, "bind_session", profile_disabled_during_create)
    before = env.persisted()
    response = await env.create(transport, sandbox_profile_id="build")
    assert response.status_code == 409, response.text
    after = env.persisted()
    assert after[0] == before[0]
    if transport == "json":
        assert after[1] == before[1]
    else:
        new_bundles = set(after[1]) - set(before[1])
        assert len(new_bundles) == 1
        uploaded_agent_id = next(iter(new_bundles)).split("/")[0]
        uploaded_agent = env.app.state.agent_store.get(uploaded_agent_id)
        assert uploaded_agent is not None
        assert uploaded_agent.bundle_location in new_bundles
    assert env.recording.allocations == []


class TestProviderManagedProfiles:
    async def test_legacy_unprofiled_runner_rotation_retains_host_after_opt_in(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
        for runner_id in ("legacy-runner", "ordinary-runner"):
            register_test_runner(env.app, runner_id, harnesses=["codex"], owner=_OWNER)
        monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        source_id = response.json()["id"]
        host_id = uuid.uuid4().hex
        env.hosts.register_managed_host(
            host_id=host_id,
            name="legacy-managed-host",
            user_id=_OWNER,
            token="legacy-launch-token",
            provider=env.provider,
            sandbox_id="legacy-sandbox",
            token_expires_at=2_000_000_000,
        )
        env.conversations.set_host_id(source_id, host_id, "/workspace")
        env.conversations.replace_runner_id(source_id, "legacy-runner")
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        target_id = response.json()["id"]
        response = await env.client.patch(
            f"/v1/sessions/{target_id}", json={"runner_id": "legacy-runner"}
        )
        assert response.status_code == 200, response.text
        target = env.conversations.get_conversation(target_id)
        assert target.runner_id == "legacy-runner"
        assert target.host_id == host_id and target.workspace == "/workspace"
        assert env.catalog.get_session_snapshot(target_id) is None
        for runner_id in ("", "ordinary-runner"):
            response = await env.client.patch(
                f"/v1/sessions/{source_id}", json={"runner_id": runner_id}
            )
            assert response.status_code == 200, response.text
        assert env.catalog.admit_runner_connection("legacy-runner")
        assert env.conversations.get_conversation(target_id).host_id == host_id
        assert env.recording.allocations == []
        assert env.recording.selections == []

    async def test_scheduled_launch_uses_catalog_and_requires_selection(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        conversation = env.conversations.get_conversation(session_id)
        assert conversation is not None
        require_selection = Mock(wraps=env.catalog.require_selection)
        monkeypatch.setattr(env.catalog, "require_selection", require_selection)
        failed = asyncio.Event()
        loop = asyncio.get_running_loop()
        schedules = Mock()
        schedules.get_running_run_by_conversation.return_value = SimpleNamespace(id="profile-run")
        schedules.update_run.side_effect = lambda *a, **kw: loop.call_soon_threadsafe(failed.set)
        deps = FireDeps(
            scheduled_task_store=schedules,
            agent_store=env.app.state.agent_store,
            conversation_store=env.conversations,
            permission_store=None,
            host_store=env.hosts,
            host_registry=None,
            sandbox_config=env.app.state.sandbox_config,
            managed_launches=env.app.state.managed_launches,
            app_state=env.app.state,
        )
        _make_managed_sandbox_start(deps)(
            conversation,
            SimpleNamespace(
                user_id=_OWNER,
                agent_id=env.agent_id,
                execution_target="managed_sandbox",
                workspace=None,
                # A failed launch checks whether the task is a Slack manager's first start.
                prompt="Check the sandbox profile",
            ),
            uuid.uuid4().hex,
            _STAGED_LAUNCH_ERRORS,
        )
        await asyncio.wait_for(failed.wait(), timeout=10)
        assert schedules.update_run.call_args.kwargs["status"] == "failed"
        assert schedules.update_run.call_args.kwargs["error_code"] == "sandbox_create_failed"
        assert "Choose a sandbox profile" in schedules.update_run.call_args.kwargs["error"]
        require_selection.assert_called_once_with(None, user_id=_OWNER)
        launch = env.app.state.managed_launches.get(session_id)
        assert launch is not None and launch.settled.is_set() and launch.error
        assert env.recording.allocations == []
        assert env.recording.selections == []
        assert env.conversations.get_conversation(session_id).host_id is None

    @pytest.mark.parametrize("operation", ["clear", "fork"])
    @pytest.mark.parametrize("revoked", [False, True])
    async def test_patch_rotates_managed_runner_only_after_profile_authorization(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch, operation: str, revoked: bool
    ) -> None:
        source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        source = env.conversations.get_conversation(source_id)
        assert source is not None
        env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
        register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
        env.conversations.replace_runner_id(source_id, "profile-runner")
        notify = AsyncMock(return_value=None)
        monkeypatch.setattr(sessions_routes, "_get_runner_client", notify)
        # Existing native clients create, bind the replacement, then detach the source.
        response = await env.client.post(
            f"/v1/sessions/{source_id}/fork" if operation == "fork" else "/v1/sessions",
            json={} if operation == "fork" else {"agent_id": env.agent_id},
        )
        assert response.status_code == 201, response.text
        target_id = response.json()["id"]
        target_profile = env.catalog.get_session_snapshot(target_id)
        assert target_profile is None
        if revoked:
            env.recording.allowed_users.clear()
        notify.reset_mock()
        monkeypatch.setattr(
            env.conversations,
            "list_conversations_by_runner_id",
            Mock(side_effect=AssertionError("Unbounded runner lookup")),
        )
        response = await env.client.patch(f"/v1/sessions/{source_id}", json={"runner_id": ""})
        assert response.status_code == 400, response.text
        assert env.conversations.get_conversation(source_id).runner_id == "profile-runner"
        response = await env.client.patch(
            f"/v1/sessions/{target_id}", json={"runner_id": "profile-runner"}
        )
        assert response.status_code == (403 if revoked else 200), response.text
        assert "private" not in response.text
        target = env.conversations.get_conversation(target_id)
        assert target is not None
        if revoked:
            assert target.runner_id is None
            assert env.catalog.get_session_snapshot(target_id) == target_profile
            notify.assert_not_awaited()
        else:
            assert target.runner_id == "profile-runner"
            assert (target.host_id, target.workspace, target.git_branch) == (
                source.host_id,
                source.workspace,
                source.git_branch,
            )
            assert env.catalog.get_session_snapshot(target_id) == env.catalog.get_session_snapshot(
                source_id
            )
            response = await env.client.patch(f"/v1/sessions/{source_id}", json={"runner_id": ""})
            assert response.status_code == 200, response.text
            detached = env.conversations.get_conversation(source_id)
            assert detached is not None and detached.runner_id is None
            assert detached.host_id == source.host_id
            assert env.conversations.get_runner_host_ids("profile-runner") == [source.host_id]
            response = await env.client.patch(f"/v1/sessions/{target_id}", json={"runner_id": ""})
            assert response.status_code == 400, response.text
        assert env.recording.allocations == [_PROVIDER_CONFIG]

    @pytest.mark.parametrize("conflict", ["owner", "profile", "ambiguous"])
    async def test_patch_rotation_rejects_untrusted_host_or_profile(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch, conflict: str
    ) -> None:
        source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        source = env.conversations.get_conversation(source_id)
        assert source is not None and source.host_id
        env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
        register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
        env.conversations.replace_runner_id(source_id, "profile-runner")
        monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        target_id = response.json()["id"]
        if conflict == "owner":
            get_host = env.hosts.get_host

            def other_owner(host_id):
                host = get_host(host_id)
                return dataclasses.replace(host, user_id="another@example.test") if host else None

            monkeypatch.setattr(env.hosts, "get_host", other_owner)
        elif conflict == "profile":
            snapshot = env.catalog.get_session_snapshot(source_id)
            assert snapshot is not None
            env.catalog._store.bind_session(target_id, {**snapshot, "revision": "other-revision"})
        else:
            other = env.conversations.create_conversation(runner_id="profile-runner")
            env.conversations.set_host_id(other.id, uuid.uuid4().hex, "/different")
        before = env.catalog.get_session_snapshot(target_id)
        response = await env.client.patch(
            f"/v1/sessions/{target_id}", json={"runner_id": "profile-runner"}
        )
        assert (
            response.status_code == {"owner": 403, "profile": 409, "ambiguous": 400}[conflict]
        ), response.text
        target = env.conversations.get_conversation(target_id)
        assert target is not None and target.host_id is None and target.runner_id is None
        assert env.catalog.get_session_snapshot(target_id) == before
        assert env.recording.allocations == [_PROVIDER_CONFIG]

    async def test_patch_reauthorizes_side_chat_but_keeps_ordinary_runner_binding(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
        register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
        register_test_runner(env.app, "ordinary-runner", harnesses=["codex"], owner=_OWNER)
        env.conversations.replace_runner_id(source_id, "profile-runner")
        monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
        response = await env.client.post(
            f"/v1/sessions/{source_id}/fork", json={"side_chat": True}
        )
        assert response.status_code == 201, response.text
        side_id = response.json()["id"]
        response = await env.client.patch(
            f"/v1/sessions/{side_id}", json={"runner_id": "profile-runner"}
        )
        assert response.status_code == 200, response.text
        assert env.conversations.get_conversation(side_id).runner_id == "profile-runner"
        assert (
            await env.client.patch(f"/v1/sessions/{side_id}", json={"runner_id": ""})
        ).status_code == 200
        env.recording.allowed_users.clear()
        response = await env.client.patch(
            f"/v1/sessions/{side_id}", json={"runner_id": "profile-runner"}
        )
        assert response.status_code == 403, response.text
        assert env.conversations.get_conversation(side_id).runner_id is None
        response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert response.status_code == 201, response.text
        ordinary_id = response.json()["id"]
        for runner_id in ("ordinary-runner", ""):
            response = await env.client.patch(
                f"/v1/sessions/{ordinary_id}", json={"runner_id": runner_id}
            )
            assert response.status_code == 200, response.text
            assert env.conversations.get_conversation(ordinary_id).runner_id == (runner_id or None)
        assert env.recording.allocations == [_PROVIDER_CONFIG]

    @pytest.mark.parametrize("transport", ["json", "multipart"])
    async def test_create_selects_provider_settings_and_saves_only_reference(
        self, env: _Env, transport: str
    ) -> None:
        session_id = await env.settled(
            await env.create(
                transport,
                sandbox_profile_id="build",
                sandbox_profile_revision=_PROVIDER_PROFILE.revision,
            )
        )
        assert env.recording.allocations == [_PROVIDER_CONFIG]
        snapshot = env.catalog.get_session_snapshot(session_id)
        assert snapshot == {**env.profile, "user_id": _OWNER, "workspace_id": 0}
        assert "config" not in snapshot
        assert env.recording.selections
        assert all(
            selection == (SandboxProfileContext(user_id=_OWNER, workspace_id=0), _PROVIDER_PROFILE)
            for selection in env.recording.selections
        )

    @pytest.mark.parametrize("transport", ["json", "multipart"])
    @pytest.mark.parametrize("empty_catalog", [False, True])
    async def test_missing_selection_fails_before_persistence_or_allocation(
        self, env: _Env, transport: str, empty_catalog: bool
    ) -> None:
        if empty_catalog:
            env.recording.allowed_users.clear()
        before = env.persisted()
        for provider in (env.provider, None):
            response = await env.create(transport, sandbox_provider=provider)
            assert response.status_code == 422, response.text
            assert env.persisted() == before
            assert env.recording.allocations == []
            assert env.recording.selections == []

    @pytest.mark.parametrize("transport", ["json", "multipart"])
    async def test_provider_can_deny_a_listed_profile_at_create(
        self, env: _Env, transport: str
    ) -> None:
        env.recording.selection_error = SandboxProfileAccessDenied("private directory result")
        before = env.persisted()
        response = await env.create(transport, sandbox_profile_id="build")
        assert response.status_code == 403, response.text
        assert "private directory" not in response.text
        assert env.persisted() == before
        assert env.recording.allocations == []
        assert env.recording.selections

    async def test_fork_reauthorizes_and_records_the_new_caller(self, env: _Env) -> None:
        source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        source_snapshot = env.catalog.get_session_snapshot(source_id)
        env.client.headers["X-Forwarded-Email"] = _OTHER_USER
        before = env.persisted()
        response = await env.client.post(
            f"/v1/sessions/{source_id}/fork",
            json={
                "host_type": "managed",
                "sandbox_profile_id": "build",
                "sandbox_profile_revision": _PROVIDER_PROFILE.revision,
            },
        )
        assert response.status_code == 403, response.text
        assert env.persisted() == before
        assert len(env.recording.allocations) == 1
        env.recording.allowed_users.add(_OTHER_USER)
        fork_id = await env.settled(
            await env.client.post(
                f"/v1/sessions/{source_id}/fork",
                json={
                    "host_type": "managed",
                    "sandbox_profile_id": "build",
                    "sandbox_profile_revision": _PROVIDER_PROFILE.revision,
                },
            )
        )
        assert env.catalog.get_session_snapshot(fork_id) == {
            **env.profile,
            "user_id": _OTHER_USER,
            "workspace_id": 0,
        }
        assert env.catalog.get_session_snapshot(source_id) == source_snapshot
        assert env.recording.allocations == [_PROVIDER_CONFIG, _PROVIDER_CONFIG]

    @pytest.mark.parametrize("gone", [False, True], ids=["resume", "replace"])
    async def test_wake_reauthorizes_saved_identity_on_fresh_launchers(
        self, env: _Env, gone: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        event_loop_thread = threading.get_ident()
        selection_threads = []
        select = _ProviderLauncher.select_profile

        def select_off_event_loop(launcher, context, profile):
            selection_threads.append(threading.get_ident())
            select(launcher, context, profile)

        monkeypatch.setattr(_ProviderLauncher, "select_profile", select_off_event_loop)
        session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        assert selection_threads and event_loop_thread not in selection_threads
        selection_threads.clear()
        before = env.conversations.get_conversation(session_id)
        assert before is not None and before.host_id is not None
        host = env.hosts.get_host(before.host_id)
        assert host is not None
        snapshot = env.catalog.get_session_snapshot(session_id)
        env.app.state.sandbox_profiles = SandboxProfileCatalog(
            env.conversations, env.app.state.sandbox_config, env.hosts
        )
        env.client.headers["X-Forwarded-Email"] = _OTHER_USER
        env.recording.selections.clear()
        env.recording.gone = gone
        await env.wake(session_id)
        assert selection_threads and event_loop_thread not in selection_threads
        assert env.app.state.managed_launches.get(session_id) is None
        assert env.recording.selections
        assert all(
            selection == (SandboxProfileContext(user_id=_OWNER, workspace_id=0), _PROVIDER_PROFILE)
            for selection in env.recording.selections
        )
        assert env.recording.resumes == [(host.sandbox_id, _PROVIDER_CONFIG)]
        assert env.recording.allocations == [_PROVIDER_CONFIG] * (2 if gone else 1)
        assert env.catalog.get_session_snapshot(session_id) == snapshot
        after = env.conversations.get_conversation(session_id)
        assert after is not None and after.host_id == before.host_id
        replacement = env.hosts.get_host(after.host_id)
        assert replacement is not None
        assert (replacement.sandbox_id != host.sandbox_id) is gone

    @pytest.mark.parametrize("revoked", [False, True])
    @pytest.mark.parametrize("command", ["clear", "rewind"])
    async def test_offline_clear_continuation_keeps_the_accepted_profile(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch, command: str, revoked: bool
    ) -> None:
        """A claude-sdk ``/clear`` or ``/rewind`` with no live runner hands on the profile.

        The continuation is bound to the source's host alone, so it must carry
        the accepted reference itself: after the source is deleted it still
        wakes the sandbox. A profile revoked since it was accepted refuses the
        command, leaving no continuation and the source where it was.
        """
        source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        source = env.conversations.get_conversation(source_id)
        assert source is not None and source.host_id is not None
        snapshot = env.catalog.get_session_snapshot(source_id)
        assert snapshot is not None
        monkeypatch.setattr(sessions_routes, "_resolve_harness", lambda *_a, **_k: "claude-sdk")
        monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
        if command == "rewind":
            [prompt] = env.conversations.append(
                source_id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="resp_rewind",
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "Q1"}]
                        ),
                    )
                ],
            )
        sessions_before = env.persisted()[0]
        if revoked:
            env.recording.allowed_users.clear()

        cleared = await (
            env.client.post(f"/v1/sessions/{source_id}/events", json={"type": "clear", "data": {}})
            if command == "clear"
            else env.client.post(f"/v1/sessions/{source_id}/rewind", json={"item_id": prompt.id})
        )

        if revoked:
            assert cleared.status_code == 403, cleared.text
            assert env.persisted()[0] == sessions_before
            after = env.conversations.get_conversation(source_id)
            assert after is not None
            assert (after.host_id, after.workspace, after.runner_id) == (
                source.host_id,
                source.workspace,
                source.runner_id,
            )
            assert env.catalog.get_session_snapshot(source_id) == snapshot
            return
        assert cleared.status_code == (202 if command == "clear" else 200), cleared.text
        continuation_id = cleared.json()["session_id"]
        continuation = env.conversations.get_conversation(continuation_id)
        assert continuation is not None
        assert (continuation.host_id, continuation.runner_id) == (source.host_id, None)
        assert env.catalog.get_session_snapshot(continuation_id) == snapshot

        deleted = await env.client.delete(f"/v1/sessions/{source_id}")
        assert deleted.status_code == 200, deleted.text
        env.recording.selections.clear()
        await env.wake(continuation_id)

        launch = env.app.state.managed_launches.get(continuation_id)
        assert launch is None, launch.error
        assert env.recording.selections
        woken = env.conversations.get_conversation(continuation_id)
        assert woken is not None and woken.host_id == source.host_id

    async def test_refused_live_clear_keeps_the_runner_client(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``/clear`` its continuation would be refused for never frees the live client.

        The profile is revoked, so the continuation can't take over the
        sandbox; that is found before the runner is asked to drop the source's
        SDK client, which would otherwise force a transcript replay next turn.
        """
        source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
        register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
        env.conversations.replace_runner_id(source_id, "profile-runner")
        sent: list[str] = []

        def runner(request: httpx.Request) -> httpx.Response:
            sent.append(request.content.decode())
            return httpx.Response(200, json={})

        runner_client = AsyncClient(transport=httpx.MockTransport(runner), base_url="http://r")
        monkeypatch.setattr(sessions_routes, "_resolve_harness", lambda *_a, **_k: "claude-sdk")
        monkeypatch.setattr(
            sessions_routes, "_get_runner_client", AsyncMock(return_value=runner_client)
        )
        sessions_before = env.persisted()[0]
        env.recording.allowed_users.clear()

        cleared = await env.client.post(
            f"/v1/sessions/{source_id}/events", json={"type": "clear", "data": {}}
        )

        assert cleared.status_code == 403, cleared.text
        assert not [body for body in sent if '"clear"' in body]
        assert env.persisted()[0] == sessions_before
        source = env.conversations.get_conversation(source_id)
        assert source is not None and source.runner_id == "profile-runner"
        await runner_client.aclose()

    @pytest.mark.parametrize("failure", ["revoked", "revision-retired", "unavailable"])
    async def test_wake_denial_prevents_resume_and_allocation(
        self, env: _Env, failure: str
    ) -> None:
        session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        snapshot = env.catalog.get_session_snapshot(session_id)
        if failure == "revoked":
            env.recording.allowed_users.clear()
        elif failure == "revision-retired":
            env.recording.provider_profile = _PROVIDER_PROFILE.model_copy(
                update={"revision": "replacement-revision"}
            )
        else:
            env.recording.selection_error = RuntimeError("private provider credential")
        await env.wake(session_id)
        launch = env.app.state.managed_launches.get(session_id)
        assert launch is not None and launch.settled.is_set()
        assert launch.error and "private" not in launch.error
        assert env.recording.resumes == []
        assert env.recording.allocations == [_PROVIDER_CONFIG]
        assert env.catalog.get_session_snapshot(session_id) == snapshot

    async def test_revocation_after_missing_sandbox_blocks_replacement(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        env.recording.gone = True
        resume = _ProviderLauncher.resume

        def resume_then_revoke(launcher: _ProviderLauncher, sandbox_id: str) -> None:
            try:
                resume(launcher, sandbox_id)
            finally:
                env.recording.allowed_users.clear()

        monkeypatch.setattr(_ProviderLauncher, "resume", resume_then_revoke)
        await env.wake(session_id)
        launch = env.app.state.managed_launches.get(session_id)
        assert launch is not None and launch.settled.is_set()
        assert launch.error and "private" not in launch.error
        assert len(env.recording.resumes) == 1
        assert env.recording.allocations == [_PROVIDER_CONFIG]


async def test_missing_host_during_wake_reports_host_loss_without_profile_auth(env: _Env) -> None:
    response = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    env.conversations.set_host_id(session_id, uuid.uuid4().hex, "/workspace")
    await env.wake(session_id)
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None and launch.settled.is_set()
    assert launch.error == "managed host not found"
    assert env.recording.selections == []
    assert env.recording.allocations == []
    assert env.recording.resumes == []


@pytest.mark.parametrize("transport", ["json", "multipart", "fork"])
async def test_revocation_after_acceptance_preserves_owned_failed_session(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    source_id = None
    if transport == "fork":
        source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
        env.recording.allowed_users.add(_OTHER_USER)
        env.client.headers["X-Forwarded-Email"] = _OTHER_USER
    before_allocations = len(env.recording.allocations)
    original_bind = env.catalog.bind_session

    def revoke_after_acceptance(session_id, snapshot):
        original_bind(session_id, snapshot)
        env.recording.allowed_users.clear()

    monkeypatch.setattr(env.catalog, "bind_session", revoke_after_acceptance)
    announce = Mock()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._announce_session_added", announce
    )
    response = (
        await env.client.post(
            f"/v1/sessions/{source_id}/fork",
            json={
                "host_type": "managed",
                "sandbox_profile_id": "build",
                "sandbox_profile_revision": _PROVIDER_PROFILE.revision,
            },
        )
        if source_id is not None
        else await env.create(transport, sandbox_profile_id="build")
    )
    assert response.status_code == 201, response.text
    session_id = response.json().get("session_id", response.json().get("id"))
    launch = env.app.state.managed_launches.get(session_id)
    assert launch is not None
    await asyncio.wait_for(launch.settled.wait(), timeout=10)
    assert launch.error == "Sandbox profile access denied"
    conversation = env.conversations.get_conversation(session_id)
    assert conversation is not None and conversation.host_id is None
    assert env.app.state.agent_store.get(conversation.agent_id) is not None
    assert env.catalog.get_session_snapshot(session_id) is not None
    announce.assert_called_once_with(_OTHER_USER if source_id else _OWNER, session_id)
    visible = await env.client.get(f"/v1/sessions/{session_id}")
    assert visible.status_code == 200, visible.text
    assert len(env.recording.allocations) == before_allocations
    if source_id is not None:
        source = env.conversations.get_conversation(source_id)
        assert source is not None and source.agent_id != conversation.agent_id
        assert env.app.state.agent_store.get(source.agent_id) is not None


@pytest.mark.parametrize("caller", [_OWNER, _OTHER_USER])
async def test_rejected_fork_cleans_private_copy_and_preserves_source(
    env: _Env, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    source = env.conversations.get_conversation(source_id)
    assert source is not None
    env.recording.allowed_users.add(caller)
    env.client.headers["X-Forwarded-Email"] = caller
    rejected_agents = []
    announce = Mock()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._announce_session_added", announce
    )

    def revoked_during_fork(session_id, snapshot):
        fork = env.conversations.get_conversation(session_id)
        assert fork is not None
        assert env.app.state.agent_store.get(fork.agent_id) is not None
        rejected_agents.append(fork.agent_id)
        raise HTTPException(status_code=403, detail="Sandbox profile access denied")

    monkeypatch.setattr(env.catalog, "bind_session", revoked_during_fork)
    before = env.persisted()
    response = await env.client.post(
        f"/v1/sessions/{source_id}/fork",
        json={
            "host_type": "managed",
            "sandbox_profile_id": "build",
            "sandbox_profile_revision": _PROVIDER_PROFILE.revision,
        },
    )
    assert response.status_code == 403, response.text
    assert env.persisted() == before
    assert len(rejected_agents) == 1
    announce.assert_not_called()
    if caller == _OTHER_USER:
        assert rejected_agents[0] != source.agent_id
        assert env.app.state.agent_store.get(rejected_agents[0]) is None
    else:
        assert rejected_agents == [source.agent_id]
    assert env.app.state.agent_store.get(source.agent_id) is not None
    assert env.conversations.get_conversation(source_id) == source
    assert len(env.recording.allocations) == 1


@pytest.mark.parametrize("detach_source", [False, True])
async def test_profiled_rotation_init_failure_preserves_last_host_association(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    detach_source: bool,
) -> None:
    from omnigent.server.routes.sessions import routes_core

    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    source = env.conversations.get_conversation(source_id)
    assert source is not None and source.host_id is not None
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(source_id, "profile-runner")
    target = env.conversations.create_conversation(
        agent_id=env.agent_id,
        title="Before failed rotation",
        inference_snapshot={"runtime_config": {}},
    )

    async def reject_initialization(*args, **kwargs):
        # The source may detach while the replacement's initialization is pending.
        if detach_source:
            detached = await env.client.patch(f"/v1/sessions/{source_id}", json={"runner_id": ""})
            assert detached.status_code == 200, detached.text
        return Response(409, json={"error": "configuration rejected"})

    runner_post = AsyncMock(side_effect=reject_initialization)
    monkeypatch.setattr(
        sessions_routes,
        "_get_runner_client",
        AsyncMock(return_value=SimpleNamespace(post=runner_post)),
    )
    relay = AsyncMock()
    monkeypatch.setattr(routes_core, "_ensure_runner_relay_ready", relay)
    response = await env.client.patch(
        f"/v1/sessions/{target.id}",
        json={"runner_id": "profile-runner", "title": "Must not apply"},
    )

    assert response.status_code == 503, response.text
    assert "did not accept" in response.text
    saved = env.conversations.get_conversation(target.id)
    assert saved is not None
    assert saved.runner_id == ("profile-runner" if detach_source else None)
    assert (saved.host_id, saved.workspace, saved.git_branch) == (
        source.host_id,
        source.workspace,
        source.git_branch,
    )
    assert saved.title == target.title
    assert env.conversations.get_runner_host_ids("profile-runner") == [source.host_id]
    assert env.catalog.get_session_snapshot(target.id) == env.catalog.get_session_snapshot(
        source_id
    )
    runner_post.assert_awaited_once()
    assert (
        runner_post.call_args.kwargs["json"]["session_init"]["snapshot"]["inference_config"] == {}
    )
    relay.assert_not_awaited()


@pytest.mark.parametrize("previous_runner", [None, "previous-runner"])
async def test_profiled_side_chat_init_failure_restores_runner(
    env: _Env, monkeypatch: pytest.MonkeyPatch, previous_runner: str | None
) -> None:
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(source_id, "profile-runner")
    target = env.conversations.create_conversation(
        agent_id=env.agent_id,
        inference_snapshot={"runtime_config": {}},
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source_id},
        runner_id=previous_runner,
    )
    env.catalog.bind_session(target.id, env.profile)
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))

    response = await env.client.patch(
        f"/v1/sessions/{target.id}", json={"runner_id": "profile-runner"}
    )

    assert response.status_code == 503, response.text
    saved = env.conversations.get_conversation(target.id)
    assert saved is not None and saved.runner_id == previous_runner and saved.host_id is None
    assert env.conversations.get_conversation(source_id).runner_id == "profile-runner"


@pytest.mark.parametrize("previous_runner", [None, "previous-runner"])
@pytest.mark.parametrize("race_window", ["before_reload", "during_init"])
@pytest.mark.parametrize("profiled_rotation", [False, True])
async def test_runner_rotation_init_failure_preserves_newer_binding(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    previous_runner: str | None,
    race_window: str,
    profiled_rotation: bool,
) -> None:
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    source = env.conversations.get_conversation(source_id)
    assert source is not None
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
    register_test_runner(env.app, "ordinary-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(source_id, "profile-runner")
    target = env.conversations.create_conversation(
        agent_id=env.agent_id,
        runner_id=previous_runner,
        inference_snapshot={"runtime_config": {}},
        labels=(
            {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source_id}
            if previous_runner is not None and profiled_rotation
            else None
        ),
    )
    if previous_runner is not None and profiled_rotation:
        env.catalog.bind_session(target.id, env.profile)

    def replace_binding() -> None:
        if profiled_rotation:
            # A replacement runner may update both sessions during initialization.
            env.conversations.replace_runner_id(source_id, "newer-runner")
            env.conversations.replace_runner_id(target.id, "newer-runner")
        else:
            rotation_args = {
                "conversation_store": env.conversations,
                "host_store": env.hosts,
                "user_id": _OWNER,
            }
            for session_id, runner_id in (
                (target.id, None),
                (target.id, "profile-runner"),
                (source_id, None),
            ):
                current = env.conversations.get_conversation(session_id)
                assert current is not None
                assert env.catalog.reassign_runner(current, runner_id, **rotation_args)

    async def reject_initialization(*args, **kwargs):
        if race_window == "during_init":
            replace_binding()
        return Response(409, json={"error": "configuration rejected"})

    async def get_runner_client(*args, **kwargs):
        if race_window == "before_reload":
            replace_binding()
        return SimpleNamespace(post=AsyncMock(side_effect=reject_initialization))

    monkeypatch.setattr(sessions_routes, "_get_runner_client", get_runner_client)
    response = await env.client.patch(
        f"/v1/sessions/{target.id}",
        json={"runner_id": "profile-runner" if profiled_rotation else "ordinary-runner"},
    )

    assert response.status_code == 503, response.text
    saved = env.conversations.get_conversation(target.id)
    assert saved is not None
    assert saved.runner_id == ("newer-runner" if profiled_rotation else "profile-runner")
    assert saved.host_id == (
        None if previous_runner is not None and profiled_rotation else source.host_id
    )
    if not profiled_rotation:
        assert env.conversations.get_runner_host_ids("profile-runner") == [source.host_id]


@pytest.mark.parametrize("previous_runner", [None, "previous-runner"])
async def test_flag_off_init_rollback_keeps_legacy_store_calls(
    env: _Env, monkeypatch: pytest.MonkeyPatch, previous_runner: str | None
) -> None:
    env.app.state.sandbox_profiles = None
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "ordinary-runner", harnesses=["codex"], owner=_OWNER)
    target = env.conversations.create_conversation(
        agent_id=env.agent_id,
        runner_id=previous_runner,
        inference_snapshot={"runtime_config": {}, "harness": "codex"},
    )
    replace = env.conversations.replace_runner_id
    clear = env.conversations.clear_runner_id

    # A runner write requires the runner the request read (so a move's claim
    # taken meanwhile survives); nothing profile-specific is passed.
    def legacy_replace(session_id, runner_id, **kwargs):
        assert set(kwargs) <= {"expected_runner"}
        return replace(session_id, runner_id, **kwargs)

    def legacy_clear(session_id, **kwargs):
        assert set(kwargs) <= {"expected_runner"}
        return clear(session_id, **kwargs)

    monkeypatch.setattr(env.conversations, "replace_runner_id", legacy_replace)
    monkeypatch.setattr(env.conversations, "clear_runner_id", legacy_clear)
    monkeypatch.setattr(
        env.conversations,
        "rollback_runner_reassignment",
        Mock(side_effect=AssertionError("Profile rollback must remain inactive")),
    )
    monkeypatch.setattr(sessions_routes, "_get_runner_client", AsyncMock(return_value=None))
    response = await env.client.patch(
        f"/v1/sessions/{target.id}", json={"runner_id": "ordinary-runner"}
    )

    assert response.status_code == 503, response.text
    assert env.conversations.get_conversation(target.id).runner_id == previous_runner
    cleared = await env.client.patch(f"/v1/sessions/{target.id}", json={"runner_id": ""})
    assert cleared.status_code == 200, cleared.text


async def test_profile_adoption_rejects_already_bound_unprofiled_target(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(source_id, "profile-runner")
    target = env.conversations.create_conversation(
        agent_id=env.agent_id, runner_id="ordinary-runner"
    )
    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(sessions_routes, "_get_runner_client", notify)

    response = await env.client.patch(
        f"/v1/sessions/{target.id}", json={"runner_id": "profile-runner"}
    )

    assert response.status_code == 400, response.text
    assert env.conversations.get_conversation(target.id) == target
    assert env.catalog.get_session_snapshot(target.id) is None
    assert env.catalog._store.get_session_host_id(target.id) is None
    notify.assert_not_awaited()


@pytest.mark.parametrize("operation", ["clear", "replace"])
async def test_stale_ordinary_patch_preserves_managed_rotation(
    env: _Env, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
    register_test_runner(env.app, "ordinary-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(source_id, "profile-runner")
    source = env.conversations.get_conversation(source_id)
    assert source is not None
    target = env.conversations.create_conversation(agent_id=env.agent_id)
    method = "clear_runner_id" if operation == "clear" else "replace_runner_id"
    write = getattr(env.conversations, method)

    def rotate_before_stale_write(*args, **kwargs):
        rotation_args = {
            "conversation_store": env.conversations,
            "host_store": env.hosts,
            "user_id": _OWNER,
        }
        assert env.catalog.reassign_runner(target, "profile-runner", **rotation_args)
        assert env.catalog.reassign_runner(source, None, **rotation_args)
        return write(*args, **kwargs)

    monkeypatch.setattr(env.conversations, method, rotate_before_stale_write)
    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(sessions_routes, "_get_runner_client", notify)
    response = await env.client.patch(
        f"/v1/sessions/{target.id}",
        json={"runner_id": "" if operation == "clear" else "ordinary-runner"},
    )

    assert response.status_code == 400, response.text
    assert "binding changed" in response.text
    saved = env.conversations.get_conversation(target.id)
    assert saved is not None and saved.runner_id == "profile-runner"
    assert saved.host_id == source.host_id
    assert env.conversations.get_conversation(source_id).runner_id is None
    assert env.conversations.get_runner_host_ids("profile-runner") == [source.host_id]
    assert env.catalog.get_session_snapshot(target.id) == env.profile
    notify.assert_not_awaited()


@pytest.mark.parametrize("race", ["target_rebound", "source_detached"])
async def test_rejected_rotation_does_not_commit_profile_affinity(
    env: _Env, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    source_id = await env.settled(await env.create("json", sandbox_profile_id="build"))
    env.app.state.tunnel_registry = env.app.state.profile_test_tunnels
    register_test_runner(env.app, "profile-runner", harnesses=["codex"], owner=_OWNER)
    env.conversations.replace_runner_id(source_id, "profile-runner")
    target = env.conversations.create_conversation(agent_id=env.agent_id)
    rotate = env.conversations.reassign_runner_with_host

    def change_binding_before_rotation(*args, **kwargs):
        if race == "target_rebound":
            env.conversations.replace_runner_id(target.id, "ordinary-runner")
        else:
            env.conversations.clear_runner_id(source_id)
        return rotate(*args, **kwargs)

    monkeypatch.setattr(
        env.conversations, "reassign_runner_with_host", change_binding_before_rotation
    )
    response = await env.client.patch(
        f"/v1/sessions/{target.id}", json={"runner_id": "profile-runner"}
    )

    assert response.status_code == 400, response.text
    saved = env.conversations.get_conversation(target.id)
    assert saved is not None
    assert saved.runner_id == ("ordinary-runner" if race == "target_rebound" else None)
    assert saved.host_id is None and saved.workspace is None
    assert env.catalog.get_session_snapshot(target.id) is None
    assert env.catalog._store.get_session_host_id(target.id) is None


@pytest.mark.parametrize(
    ("source", "factory_on", "allowed", "closed", "provider", "expected"),
    [
        ("create", True, ("provider-a",), True, None, None),
        ("create", True, ("provider-a", "provider-b"), True, None, "provider-b"),
        ("create", True, ("provider-a",), False, "provider-b", None),
        ("create", True, ("provider-a",), False, None, "provider-a"),
        ("create", True, ("provider-a",), False, "provider-a", "provider-a"),
        ("create", False, ("provider-a",), True, None, "provider-b"),
        ("scheduled", True, ("provider-a",), True, None, None),
        ("scheduled", True, ("provider-a",), False, None, "provider-a"),
        ("relaunch", True, ("provider-a",), False, None, None),
        ("relaunch", True, ("provider-a", "provider-b"), False, None, "provider-b"),
        ("create", True, None, False, None, "provider-b"),
        ("create", True, (), False, None, None),
        ("profile-create", True, ("provider-a",), False, None, "provider-a"),
        ("profile-scheduled", True, ("provider-a",), False, None, "provider-a"),
        ("policy-error", True, ("provider-a",), False, None, None),
        ("gate-once", True, ("provider-a",), False, None, "provider-a"),
        ("profile-explicit", True, ("provider-a",), False, "provider-b", None),
        ("profile-inherited", True, ("provider-a",), False, None, None),
        ("multipart", True, ("provider-a",), False, "provider-b", None),
        ("profile-project-read", True, ("provider-a",), False, None, "provider-a"),
        ("profile-fork", True, ("provider-a",), False, "provider-b", None),
        # Guards fork fallback; missed because inherited repositories were selected too late.
        ("fork-multi-repo", True, ("provider-b", "provider-a"), False, None, "provider-a"),
        ("multi-repo", True, ("provider-a",), False, None, "provider-a"),
        ("identity-lead", True, ("provider-a",), False, "provider-b", None),
        # Guards capability fallback; missed because only one allowed provider was tested.
        ("multi-repo-next", True, ("provider-b", "provider-a"), False, None, "provider-a"),
        # Guards profile inference; missed because profile requests always named a provider.
        ("profile-omitted", True, ("provider-b", "provider-a"), False, None, "provider-a"),
        # Guards construction fallback; missed because owner gates were the only failures.
        ("registry-next", True, ("provider-a", "provider-b"), False, None, "provider-b"),
        # Guards exhausted construction; missed because factories always constructed.
        ("registry-all", True, ("provider-a", "provider-b"), False, None, None),
        # Guards selected-provider checks; missed because capability checks built every provider.
        ("registry-multi", True, ("provider-a", "provider-b"), False, None, "provider-b"),
        # Guards role project reuse; missed because direct identity create bypassed the plane.
        ("role-start-read", True, ("provider-a",), False, "provider-b", None),
        # Guards default-profile fallback; missed because the first candidate had a usable profile.
        ("profile-next-default", True, ("provider-b", "provider-a"), False, None, "provider-a"),
        # Guards fresh-fire binding; missed because the first candidate always worked.
        ("profile-scheduled-next", True, ("provider-b", "provider-a"), False, None, "provider-a"),
        # Guards profile refusals; missed because exhausted candidates lost their errors.
        ("profile-denied", True, ("provider-a",), False, None, None),
        # Guards profile revisions; missed because only successful revisions were selected.
        ("profile-revision", True, ("provider-a",), False, None, None),
        # Guards explicit provider loading; missed because fallback only covered implicit choices.
        ("registry-explicit", True, ("provider-a",), False, "provider-a", None),
    ],
    ids=[
        "closed-refused",
        "next-allowed",
        "explicit-refused",
        "allowed-default",
        "allowed-explicit",
        "non-factory",
        "scheduled-refused",
        "scheduled-allowed",
        "relaunch-refused",
        "relaunch-retained",
        "unset",
        "empty-refused",
        "profile-create",
        "profile-scheduled",
        "policy-error",
        "gate-once",
        "profile-explicit",
        "profile-inherited",
        "multipart",
        "profile-project-read",
        "profile-fork",
        "fork-multi-repo",
        "multi-repo",
        "identity-lead",
        "multi-repo-next",
        "profile-omitted",
        "registry-next",
        "registry-all",
        "registry-multi",
        "role-start-read",
        "profile-next-default",
        "profile-scheduled-next",
        "profile-denied",
        "profile-revision",
        "registry-explicit",
    ],
)
async def test_factory_provider_launch_policy(
    env, db_uri, monkeypatch, source, factory_on, allowed, closed, provider, expected
):
    # Guards Factory provider admission; missed because launches used deployment defaults.
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.server.feature_flags import Feature, FeatureFlags
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests._helpers.statements import recorded_statements

    profiles_on = source.startswith("profile-")
    profile_reads = []
    launchers = []

    class ProviderLauncher(_ProviderLauncher):
        provision = _Launcher.provision
        resume = _Launcher.resume

        @property
        def capabilities(self):
            return dataclasses.replace(
                super().capabilities,
                multi_repo=source == "registry-multi" or self.provider == "provider-a",
            )

        def list_profiles(self, context):
            profile_reads.append(self.provider)
            if source == "profile-denied":
                return []
            if (
                source in ("profile-omitted", "profile-next-default", "profile-scheduled-next")
                and self.provider == "provider-b"
            ):
                return []
            return super().list_profiles(context)

        def bind_owner(self, owner):
            assert owner == _OWNER
            if self.provider == "provider-a" and closed:
                raise HTTPException(status_code=403, detail="Provider closed for owner")

    def launcher(name):
        if source == "registry-all" or (
            source in ("registry-next", "registry-multi", "registry-explicit")
            and name == "provider-a"
        ):
            from omnigent.onboarding.sandboxes.registry import SandboxRegistryError

            raise SandboxRegistryError("Provider construction failed")
        instance = ProviderLauncher(env.recording, env.hosts, owner=_OWNER)
        instance.provider = name
        instance.manages_profiles = profiles_on
        launchers.append(instance)
        return instance

    deployment = dataclasses.replace(
        env.app.state.sandbox_config,
        configs=tuple(
            dataclasses.replace(
                env.app.state.sandbox_config.default,
                provider=name,
                manages_profiles=profiles_on,
                default_profile_id="build" if profiles_on else None,
                launcher_factory=lambda name=name: launcher(name),
            )
            for name in ("provider-b", "provider-a")
        ),
    )
    monkeypatch.setattr(deployment, "factory_allowed_providers", allowed, raising=False)
    gate = Mock(wraps=getattr(deployment, "factory_project_enabled", None))
    monkeypatch.setattr(deployment, "factory_project_enabled", gate, raising=False)
    env.app.state.sandbox_config = deployment
    env.app.state.sandbox_profiles = (
        SandboxProfileCatalog(env.conversations, deployment, env.hosts) if profiles_on else None
    )
    if profiles_on:
        bindings = Mock(wraps=env.catalog.bind_session)
        monkeypatch.setattr(env.catalog, "bind_session", bindings)
    env.app.state.feature_flags = FeatureFlags(
        frozenset(
            {Feature.FACTORY, Feature.SANDBOX_PROFILES} if profiles_on else {Feature.FACTORY}
        )
    )
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Provider project", _OWNER)
    if factory_on:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=_OWNER, changes={"enabled": True}
        )
    role_agent_id = env.agent_id
    if source == "role-start-read":
        from tests.server.helpers import create_test_agent

        role_agent = await create_test_agent(
            env.client,
            executor={
                "type": "omnigent",
                "config": {"harness": "claude-sdk", "permission_mode": "default"},
            },
            include_llm=False,
        )
        role_agent_id = role_agent["id"]
        project_store = SqlAlchemyProjectStore(db_uri)
        project = project_store.get(project_id, user_id=_OWNER)
        project_store.update(
            project_id,
            user_id=_OWNER,
            config={**project.config, "host_type": "managed", "sandbox_provider": provider},
        )
    if source in ("identity-lead", "role-start-read"):
        identity = env.app.state.factory.identities.create_identity(
            project_id, actor_user_id=_OWNER, name="Developer", agent_id=role_agent_id
        )
    if source in ("profile-inherited", "profile-fork", "fork-multi-repo"):
        parent = await env.client.post("/v1/sessions", json={"agent_id": env.agent_id})
        assert parent.status_code == 201, parent.text
        parent_id = parent.json()["id"]
        if source == "fork-multi-repo":
            from omnigent.server.managed_hosts import managed_repo_labels

            repositories = [
                "https://example.test/repository-a.git",
                "https://example.test/repository-b.git",
            ]
            env.conversations.set_labels(parent_id, managed_repo_labels(repositories))
        else:
            env.catalog.bind_session(
                parent_id, env.catalog.resolve("build", provider="provider-b", user_id=_OWNER)
            )
        if source in ("profile-fork", "fork-multi-repo"):
            env.conversations.set_conversation_project(parent_id, project_id)
    if source == "profile-project-read":
        project_reads = Mock(wraps=env.app.state.factory.project)
        monkeypatch.setattr(env.app.state.factory, "project", project_reads)
    if source in (
        "create",
        "profile-create",
        "profile-explicit",
        "profile-inherited",
        "multipart",
        "profile-project-read",
        "profile-fork",
        "fork-multi-repo",
        "multi-repo",
        "identity-lead",
        "multi-repo-next",
        "profile-omitted",
        "registry-next",
        "registry-all",
        "registry-multi",
        "role-start-read",
        "profile-next-default",
        "profile-denied",
        "profile-revision",
        "registry-explicit",
    ):
        before = env.persisted()
        metadata = {"project_id": project_id, "sandbox_provider": provider}
        if source in ("multi-repo", "multi-repo-next", "registry-multi", "registry-explicit"):
            # Guards provider propagation; missed because profile-free selection returned None.
            metadata["workspaces"] = [
                "https://example.test/repository-a.git",
                "https://example.test/repository-b.git",
            ]
        if source == "identity-lead":
            # Guards one Lead lookup; missed because identity admission repeated the project gate.
            metadata["project_identity_id"] = identity.id
        if source in (
            "profile-explicit",
            "profile-fork",
            "profile-omitted",
            "profile-denied",
            "profile-revision",
        ):
            metadata["sandbox_profile_id"] = "build"
            if source == "profile-revision":
                metadata["sandbox_profile_revision"] = "outdated"
        if source == "profile-inherited":
            metadata["parent_session_id"] = parent_id
        if source in ("profile-fork", "fork-multi-repo"):
            response = await env.client.post(
                f"/v1/sessions/{parent_id}/fork",
                json={
                    "host_type": "managed",
                    "sandbox_provider": provider,
                    **({"sandbox_profile_id": "build"} if source == "profile-fork" else {}),
                },
            )
        else:
            with recorded_statements(db_uri) as statements:
                if source == "role-start-read":
                    response = await env.client.post(
                        f"/v1/projects/{project_id}/identities/{identity.id}/session", json={}
                    )
                    project_reads = [sql for sql in statements if "from projects" in sql.lower()]
                    assert len(project_reads) == 3, (
                        project_reads,
                        response.status_code,
                        response.text,
                    )
                else:
                    response = await env.create(
                        "multipart" if source == "multipart" else "json", **metadata
                    )
        if expected is None:
            refusal = {
                "profile-denied": (403, "Sandbox profile access denied"),
                "profile-revision": (409, "Sandbox profile changed. Choose a profile again."),
                "registry-explicit": (400, "Sandbox provider is unavailable"),
            }.get(source, (403, "Provider closed for owner") if closed else (400, None))
            assert response.status_code == refusal[0], response.text
            if source != "registry-explicit":
                assert env.persisted() == before
            assert env.recording.allocations == []
            if source == "identity-lead":
                lead_reads = [
                    sql
                    for sql in statements
                    if "select project_identities.id from project_identities"
                    in " ".join(sql.lower().split())
                ]
                assert len(lead_reads) == 1, lead_reads
            reason = (
                "No sandbox provider allowed for Factory projects could start for this owner"
                if provider is None and source != "profile-inherited"
                else (
                    "Sandbox provider 'provider-b' isn't allowed for Factory projects "
                    "in this deployment"
                )
            )
            assert (refusal[1] or reason) in response.text
            if source in ("registry-all", "registry-explicit"):
                assert "Provider construction failed" not in response.text
            return
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        launch = env.app.state.managed_launches.get(session_id)
        assert launch is not None
        await asyncio.wait_for(launch.settled.wait(), timeout=10)
    else:
        deps, task, session_id, host_id = await _new_continue_automation(env, db_uri)
        env.conversations.set_conversation_project(session_id, project_id)
        if source in ("scheduled", "profile-scheduled", "profile-scheduled-next"):
            launch = await _fire_session(env, deps, task, session_id, host_id)
        else:
            host = None
            if source == "relaunch":
                # The recorded host wins over a different requested provider.
                host = env.hosts.upsert_on_connect(host_id, "Recorded host", _OWNER)
                host = env.hosts.bind_sandbox(
                    host.host_id, provider="provider-b", sandbox_id="recorded-sandbox"
                )
            if source == "policy-error":
                gate.side_effect = RuntimeError("Policy store unavailable")
            if source == "gate-once":
                lead_reads = Mock(wraps=env.app.state.factory.settings.lead_exists)
                monkeypatch.setattr(env.app.state.factory.settings, "lead_exists", lead_reads)
            env.app.state.managed_launches.begin(session_id)
            launch = env.app.state.managed_launches.get(session_id)
            await _run_managed_launch(
                session_id=session_id,
                owner=_OWNER,
                sandbox_config=deployment,
                repos=(),
                tracker=env.app.state.managed_launches,
                conversation_store=env.conversations,
                host_store=env.hosts,
                host_registry=None,
                tunnel_registry=None,
                relaunch_host=host,
                provider="provider-a" if host is not None else provider,
            )
    assert launch.settled.is_set()
    if source == "gate-once":
        assert lead_reads.call_count == 1
    if source == "profile-project-read":
        assert project_reads.call_count == 1
    if source in ("profile-omitted", "profile-next-default", "profile-scheduled-next"):
        assert profile_reads == ["provider-b", "provider-a"]
    if profiles_on:
        assert env.catalog.get_session_snapshot(session_id)["provider"] == "provider-a"
        assert bindings.call_args_list
        assert all(call.args[1]["provider"] == "provider-a" for call in bindings.call_args_list)
    if allowed is None:
        gate.assert_not_called()
    conversation = env.conversations.get_conversation(session_id)
    if expected is None:
        reason = (
            "Sandbox provider 'provider-b' isn't allowed for Factory projects in this deployment"
        )
        if source == "policy-error":
            reason = "failed to resolve Factory sandbox provider"
        elif closed:
            reason = "Provider closed for owner"
        elif provider is None and source != "relaunch":
            reason = "No sandbox provider allowed for Factory projects could start for this owner"
        assert launch.error == reason
        assert env.recording.allocations == []
    else:
        assert launch.error is None, launch.error
        assert env.hosts.get_host(conversation.host_id).sandbox_provider == expected
        assert env.recording.allocations == [_PROVIDER_CONFIG if profiles_on else None]
        if source == "fork-multi-repo":
            from omnigent.server.managed_hosts import read_managed_repo_workspaces

            assert read_managed_repo_workspaces(conversation.labels) == repositories
            running = next(instance for instance in launchers if instance.host_starts)
            assert running.provider == "provider-a"
            assert all(
                any(repo in command for command in running.commands) for repo in repositories
            )
