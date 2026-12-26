"""Every Factory project role gets its own agent, minted from the one it would run."""

from __future__ import annotations

import threading
import uuid
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import builtin_agent_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identities, project_agents, role_agents
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import (
    IDENTITY_MAX_COUNT,
    LEAD_IDENTITY_UUID,
    identity_key,
)
from omnigent.factory.role_agents import (
    mint_lead_agent,
    mint_role_copy,
    native_copy_id,
    native_role_copy_source,
    role_agent_id,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
from tests._helpers.statements import recorded_statements

OWNER, MANAGER = "owner@example.com", "manager@example.com"

_SPEC = b"spec_version: 1\nname: default-agent\nexecutor:\n  config:\n    harness: claude-native\n"


def _agent(
    agents: SqlAlchemyAgentStore,
    artifacts: LocalArtifactStore,
    name: str,
    *,
    spec: bytes = _SPEC,
) -> str:
    """An agent with a real bundle: a server one, like the seeded native agents."""
    agent_id = uuid.uuid4().hex
    artifacts.put(f"{agent_id}/bundle", bundle_files({"config.yaml": spec}))
    agents.create(agent_id, name, f"{agent_id}/bundle")
    return agent_id


@pytest.fixture
def board(
    db_uri: str, tmp_path: Path
) -> Iterator[tuple[FactoryRuntime, str, SqlAlchemyAgentStore, LocalArtifactStore, str]]:
    """Alice's opted-in project with a default agent its roles would run."""
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", OWNER)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agents = SqlAlchemyAgentStore(db_uri)
    # Factory can run here, so the owner's personal listing filters project
    # agents by scope, as the server's does.
    agents.set_factory_available(lambda owner: True)
    default = _agent(agents, artifacts, "default-agent")
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=SqlProjectShareProvider(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        agent_store=agents,
        agent_cache=AgentCache(artifacts, tmp_path / "cache"),
        artifact_store=artifacts,
    )
    updated = SqlAlchemyProjectStore(db_uri).update(
        project.id, user_id=OWNER, config={"agent_id": default}
    )
    enabled = factory.settings.update(project.id, actor_user_id=OWNER, changes={"enabled": True})
    assert updated is not None and enabled is not None
    yield factory, project.id, agents, artifacts, default
    factory.close()


def _caller(factory: FactoryRuntime, project_id: str, person: str = OWNER) -> FactoryCaller:
    project = factory.project(project_id)
    assert project is not None
    return FactoryCaller(person, project, LEVEL_MANAGE)


def _role(
    factory: FactoryRuntime, caller: FactoryCaller, name: str, **body: Any
) -> dict[str, Any]:
    return identities.create_identity(factory, caller, name=name, **body)


def _minted(factory: FactoryRuntime, project_id: str, agent_id: str) -> Any:
    agent = factory.agent_store.get_for_factory(agent_id)
    assert agent is not None
    assert agent.project_id == project_id
    return agent


def test_each_new_role_gets_its_own_agent(board: Any) -> None:
    factory, project_id, agents, artifacts, default = board
    owner, manager = _caller(factory, project_id), _caller(factory, project_id, MANAGER)
    mint_lead_agent(factory, factory.project(project_id), OWNER)
    lead = factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.agent_id is not None
    # A second pass finds the Lead's agent already set and adds nothing.
    mint_lead_agent(factory, factory.project(project_id), OWNER)
    again = factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert again is not None and again.agent_id == lead.agent_id

    pm, qa = _role(factory, owner, "PM"), _role(factory, manager, "QA")

    def _stored(role: dict[str, Any]) -> str | None:
        identity = factory.identities.get_identity(project_id, role["id"])
        assert identity is not None
        return identity.agent_id

    pm_agent, qa_agent = _stored(pm), _stored(qa)
    assert pm["agent_id"] == pm_agent  # the owner sees the reference it stored
    ids = {lead.agent_id, pm_agent, qa_agent, default}
    assert len(ids) == 4 and None not in ids
    for agent_id in (pm_agent, qa_agent):
        agent = _minted(factory, project_id, agent_id)
        assert agent.created_by == OWNER
        # The copy keeps the default's name and bundle contents under its own id.
        assert agent.name == "default-agent"
        source = agents.get(default)
        assert source is not None
        assert artifacts.get(agent.bundle_location) == artifacts.get(source.bundle_location)

    # Sessions of a role run that role's agent, and the copy loads like its source.
    project = factory.project(project_id)
    assert project is not None
    start, agent = factory.identity_session_settings(project, pm["id"], explicit=set())
    assert start.fields["agent_id"] == pm_agent
    assert agent is not None and agent.id == pm_agent
    spec = factory.agent_cache.load_spec(agent.id, agent.bundle_location)
    assert spec.name == "default-agent"
    # The default is operator-authored, and the copy loads its effective spec unchanged.
    source = agents.get(default)
    assert source is not None
    assert source.operator_authored
    assert spec == factory.agent_cache.load_spec(
        source.id, source.bundle_location, expand_env=True
    )

    # The roles' agents belong to the project, not to the owner's own chats.
    personal = {item.id for item in agents.list_user_agents(OWNER).data}
    assert not {pm_agent, qa_agent, lead.agent_id} & personal
    in_project = {item.id for item in agents.list_project_agents(OWNER, project_id).data}
    assert {pm_agent, qa_agent, lead.agent_id} <= in_project


@pytest.mark.parametrize(
    ("selection", "project_harness", "saved_project_harness", "role_overrides"),
    [
        pytest.param("own", "codex-native", True, {}, id="own-different"),
        pytest.param("own", "claude-native", True, {}, id="own-matching"),
        pytest.param("default", "codex-native", True, {}, id="default-inherited"),
        pytest.param("default-copy", "codex-native", True, {}, id="copy-inherited"),
        pytest.param("deleted", "codex-native", True, {}, id="deleted-fallback"),
        pytest.param("own", "codex-native", False, {}, id="own-cold-project"),
        pytest.param("default", "codex-native", False, {}, id="default-agent-harness"),
        pytest.param("default-copy", "codex-native", False, {}, id="copy-cold-prepared"),
        pytest.param("default", "codex-native", "auto", {}, id="default-saved-auto"),
        pytest.param("own", "codex-native", "auto", {}, id="own-saved-auto"),
        pytest.param(
            "default",
            "codex-native",
            "auto",
            {"harness": "claude-native"},
            id="auto-project-explicit-role",
        ),
        pytest.param("own", "codex-native", True, {"harness": "claude-native"}, id="own-explicit"),
        pytest.param(
            "default", "codex-native", True, {"harness": "claude-native"}, id="default-explicit"
        ),
        pytest.param(
            "own",
            "codex-native",
            True,
            {"harness": "codex-native", "model": "role-model", "effort": "low"},
            id="own-model-and-effort",
        ),
        pytest.param(
            "own",
            "codex-native",
            True,
            {"harness": "claude-native", "model": "role-model"},
            id="own-model",
        ),
        pytest.param(
            "own",
            "codex-native",
            True,
            {"harness": "claude-native", "effort": "low"},
            id="own-effort",
        ),
        pytest.param(
            "own",
            "claude-native",
            True,
            {"harness": "claude-native", "model": "role-model"},
            id="own-matching-explicit-partial",
        ),
    ],
)
def test_project_harness_changes_preserve_an_own_agents_launch_defaults(
    board: Any,
    db_uri: str,
    selection: str,
    project_harness: str,
    saved_project_harness: bool | str,
    role_overrides: dict[str, str],
) -> None:
    """Roles inherit model and effort defaults only for the project's harness."""
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.server.launch_resolver import resolve_launch_harness

    factory, project_id, agents, artifacts, _default = board
    projects = SqlAlchemyProjectStore(db_uri)
    initial = factory.project(project_id)
    assert initial is not None
    project_agent_harness = "claude-native" if saved_project_harness is True else project_harness
    project_agent_id = _agent(
        agents,
        artifacts,
        CLAUDE_NATIVE_AGENT_NAME
        if selection in {"default", "default-copy"} and saved_project_harness is False
        else "project-native-agent",
        spec=_SPEC.replace(b"claude-native", project_agent_harness.encode()),
    )
    projects.update(
        project_id,
        user_id=OWNER,
        config={**initial.config, "agent_id": project_agent_id, "harness": "claude-native"},
    )
    if selection == "default-copy":
        created = _role(factory, _caller(factory, project_id), "Reviewer")
        identity = factory.identities.get_identity(project_id, created["id"])
    else:
        identity = factory.identities.create_identity(
            project_id,
            actor_user_id=OWNER,
            name="Reviewer",
            agent_id=_agent(agents, artifacts, "chosen-agent")
            if selection in {"own", "deleted"}
            else None,
        )
    assert identity is not None and "harness" not in identity.session_overrides
    identity = factory.identities.update_identity(
        project_id,
        identity.id,
        actor_user_id=OWNER,
        session_overrides=role_overrides,
    )
    assert identity is not None
    initial = factory.project(project_id)
    assert initial is not None
    project = projects.update(
        project_id,
        user_id=OWNER,
        config={
            **initial.config,
            **(
                {"harness": "auto" if saved_project_harness == "auto" else project_harness}
                if saved_project_harness
                else {}
            ),
            "model": "project-model",
            "effort": "high",
            "permission_mode": "plan" if project_harness == "claude-native" else "read-only",
        },
    )
    assert project is not None
    if not saved_project_harness:
        project = projects.update(
            project_id,
            user_id=OWNER,
            config={key: value for key, value in project.config.items() if key != "harness"},
        )
        assert project is not None
    factory.agent_cache.evict(project_agent_id)
    if selection == "deleted":
        assert identity.agent_id is not None
        assert agents.delete(identity.agent_id)
    if identity.agent_id is not None:
        factory.agent_cache.evict(identity.agent_id)
    start = factory.identity_session_fields(project, identity.id, explicit=set())
    if (
        selection == "default"
        and saved_project_harness is False
        and project_harness == "codex-native"
        and not role_overrides
    ):
        assert start.fields.get("model_override") == "project-model"
        assert start.fields.get("reasoning_effort") == "high"
    if selection == "own" and saved_project_harness is False:
        factory.agent_cache.evict(project_agent_id)
    cold_prepared_copy = (
        selection == "default-copy"
        and saved_project_harness is False
        and project_harness == "codex-native"
        and not role_overrides
    )
    if cold_prepared_copy:
        factory.agent_cache.evict(identity.agent_id)
    settings, agent = factory.identity_session_settings(
        project,
        identity.id,
        explicit=set(),
        prepared=start,
        validate_own_agent=cold_prepared_copy,
    )
    assert start.fields == settings.fields
    assert agent is not None
    spec = factory.agent_cache.peek_spec(agent.id, agent.bundle_location)
    expected_harness = canonicalize_harness(role_overrides.get("harness")) or (
        "auto"
        if saved_project_harness == "auto"
        else "claude-native"
        if selection == "own"
        else project_harness
    )
    different = saved_project_harness != "auto" and expected_harness != project_harness
    assert (
        resolve_launch_harness(agent, start.fields.get("harness_override"), spec)
        == expected_harness
    )
    assert start.fields.get("model_override") == role_overrides.get(
        "model", None if different else "project-model"
    )
    assert start.fields.get("reasoning_effort") == role_overrides.get(
        "effort", None if different else "high"
    )
    assert start.fields.get("permission_mode") == (
        None
        if selection == "own" or "harness" in role_overrides or saved_project_harness is not True
        else project.config["permission_mode"]
    )
    stored = factory.identities.get_identity(project_id, identity.id)
    assert stored is not None and stored.session_overrides == role_overrides
    view = identities.identity_view(stored, {}, None, owner=True)
    assert view["session_overrides"] == role_overrides
    if selection == "own" and saved_project_harness is True and not role_overrides:
        own_harness, _ = identities._RoleAgents(factory, project, None).launch(
            str(uuid.UUID(identity.agent_id)), {}, identity.name
        )
        assert own_harness == "claude-native"
    if selection == "deleted" and saved_project_harness is True and not role_overrides:
        permission = identities._RoleAgents(factory, project, None).permission_view(
            stored, owner=True
        )
        assert permission["effective_harness"] == project_harness
        assert permission["effective_permission_mode"] == project.config["permission_mode"]


@pytest.mark.parametrize(
    "project_harness, expected",
    [
        ("native-pi", {"model": "project-model", "effort": "high"}),
        ("native-goose", {}),
    ],
    ids=["matching-alias", "different-alias"],
)
def test_project_harness_aliases_preserve_only_matching_launch_defaults(
    project_harness: str, expected: dict[str, str]
) -> None:
    from omnigent.factory.session_overlay import with_project_defaults

    merged = with_project_defaults(
        {},
        {"harness": project_harness, "model": "project-model", "effort": "high"},
        has_own_agent=True,
        agent_harness="pi-native",
    )
    assert {key: merged[key] for key in ("model", "effort") if key in merged} == expected
    assert merged.get("harness") == (project_harness if expected else None)


@pytest.mark.parametrize("dashed", [False, True])
def test_project_harness_reads_use_cached_specs_or_native_agent_names(
    board: Any, db_uri: str, dashed: bool
) -> None:
    """Reading defaults never opens a cold project spec, including custom native agents."""
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    factory, project_id, agents, artifacts, _default = board
    for name in ("custom-project-agent", CODEX_NATIVE_AGENT_NAME):
        agent_id = _agent(
            agents,
            artifacts,
            name,
            spec=_SPEC.replace(b"claude-native", b"codex-native"),
        )
        project = SqlAlchemyProjectStore(db_uri).update(
            project_id,
            user_id=OWNER,
            config={"agent_id": str(uuid.UUID(agent_id)) if dashed else agent_id},
        )
        assert project is not None
        role_agents = identities._RoleAgents(factory, project, None)
        agent = agents.get(agent_id)
        assert agent is not None
        with recorded_statements(db_uri) as statements:
            assert role_agents.get(agent_id) is not None
            harness = role_agents.project_harness()
        assert sum("FROM agents" in sql for sql in statements) == 1
        assert harness == ("codex-native" if name == CODEX_NATIVE_AGENT_NAME else None)
        assert factory.agent_cache.peek_spec(agent.id, agent.bundle_location) is None
        factory.agent_cache.load_spec(agent.id, agent.bundle_location, expand_env=True)
        role_agents = identities._RoleAgents(factory, project, None)
        assert role_agents.project_harness() == "codex-native"


@pytest.mark.parametrize("requested_harness", ["codex-native", "claude-native", "auto", None])
def test_request_harness_controls_project_model_inheritance(
    board: Any, db_uri: str, requested_harness: str | None
) -> None:
    """Explicit request harnesses decide compatibility of inherited project model and effort."""
    from omnigent.server.launch_resolver import resolve_launch_harness
    from omnigent.server.schemas import ProjectSessionCreateRequest

    factory, project_id, agents, artifacts, default = board
    own = _agent(agents, artifacts, "own-claude")
    identity = factory.identities.create_identity(
        project_id, actor_user_id=OWNER, name="Reviewer", agent_id=own
    )
    projects = SqlAlchemyProjectStore(db_uri)
    projects.update(
        project_id,
        user_id=OWNER,
        config={
            "agent_id": default,
            "harness": "codex-native",
            "model": "project-model",
            "effort": "high",
        },
    )
    request = ProjectSessionCreateRequest(
        project_id=project_id,
        project_identity_id=identity.id,
        harness_override=requested_harness,
    )
    project = factory.project(project_id)
    assert project is not None
    start = factory.identity_session_fields(
        project,
        identity.id,
        explicit=request.model_fields_set,
        request_fields={"harness_override": request.harness_override},
    )
    agent = agents.get(own)
    assert agent is not None
    spec = factory.agent_cache.peek_spec(agent.id, agent.bundle_location)
    assert resolve_launch_harness(agent, request.harness_override, spec) == (
        requested_harness or "claude-native"
    )
    compatible = requested_harness == "codex-native"
    assert start.fields.get("model_override") == ("project-model" if compatible else None)
    assert start.fields.get("reasoning_effort") == ("high" if compatible else None)


def test_cold_project_harness_lookup_keeps_later_role_permissions_readable(board: Any) -> None:
    """A memory-only miss for the Lead must not poison an automatic role's full spec read."""
    factory, project_id, agents, _artifacts, default = board
    project = factory.project(project_id)
    assert project is not None
    mint_lead_agent(factory, project, OWNER)
    lead = factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.agent_id is not None
    lead_agent = agents.get_for_factory(lead.agent_id)
    source = agents.get(default)
    assert lead_agent is not None and source is not None
    factory.agent_cache.load_spec(lead_agent.id, lead_agent.bundle_location)
    role = factory.identities.create_identity(project_id, actor_user_id=OWNER, name="Reviewer")
    automatic = mint_role_copy(
        factory,
        project,
        source,
        native_copy_id(project_id, role.id, CLAUDE_NATIVE_AGENT_NAME),
    )
    assert automatic is not None
    role = factory.identities.update_identity(
        project_id, role.id, actor_user_id=OWNER, agent_id=automatic.id
    )
    assert role is not None
    factory.agent_cache.evict(default)
    listing = identities._RoleAgents(factory, project, None)
    listing.prefetch([lead, role])
    assert listing.permission_view(lead, owner=True)["effective_harness"] == "claude-native"
    listed_role = listing.permission_view(role, owner=True)
    individual = identities._RoleAgents(factory, project, None).permission_view(role, owner=True)
    assert listed_role["effective_harness"] == "claude-native"
    assert "plan" in listed_role["available_permission_modes"]
    assert listed_role == individual


@pytest.mark.parametrize("damage", ["archive", "schema"])
def test_a_broken_project_bundle_does_not_block_a_valid_own_agent(
    board: Any, db_uri: str, damage: str
) -> None:
    """Project metadata failures spare valid own agents while launch validation stays closed."""
    factory, project_id, agents, artifacts, _default = board
    broken_id = _agent(agents, artifacts, "broken-project-agent", spec=b"spec_version: 1\n")
    if damage == "archive":
        artifacts.put(f"{broken_id}/bundle", b"not an archive")
    own_id = _agent(agents, artifacts, "valid-role-agent")
    identity = factory.identities.create_identity(
        project_id,
        actor_user_id=OWNER,
        name="Reviewer",
        agent_id=own_id,
        session_overrides={"model": "role-model", "effort": "low"},
    )
    project = SqlAlchemyProjectStore(db_uri).update(
        project_id,
        user_id=OWNER,
        config={"agent_id": broken_id, "model": "project-model", "effort": "high"},
    )
    assert project is not None
    start = factory.identity_session_fields(project, identity.id, explicit=set())
    assert start.fields["agent_id"] == own_id
    assert start.fields["model_override"] == "role-model"
    assert start.fields["reasoning_effort"] == "low"
    assert start.project_agent_harness is None
    assert start.project_agents[broken_id] is not None

    factory.identities.update_identity(
        project_id, identity.id, actor_user_id=OWNER, agent_id=broken_id
    )
    with pytest.raises(OmnigentError, match="Couldn't read the agent"):
        factory.identity_session_fields(project, identity.id, explicit=set())


def test_broken_placement_specs_report_unavailable_without_tracebacks(
    board: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A broken role bundle keeps placement readable and reports its unavailable model quietly."""
    from starlette.requests import Request

    from omnigent.factory.identity_placement import PlacementChoices

    factory, project_id, agents, artifacts, _default = board
    agent_id = _agent(agents, artifacts, "broken-role-agent", spec=b"invalid: [")
    identity = factory.identities.create_identity(
        project_id, actor_user_id=OWNER, name="Reviewer", agent_id=agent_id
    )
    project = factory.project(project_id)
    assert project is not None
    request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace())})
    for _ in range(2):
        view = PlacementChoices(
            request, factory, project, _caller(factory, project_id), identity, [identity]
        ).view()
        assert "model" in view["unavailable"]
    warnings = [record for record in caplog.records if "spec failed to load" in record.message]
    assert warnings and all(record.exc_info is None for record in warnings)


def test_a_chosen_agent_stays_by_reference(board: Any) -> None:
    factory, project_id, agents, artifacts, _default = board
    chosen_id = uuid.uuid4().hex
    artifacts.put(f"{chosen_id}/bundle", bundle_files({"config.yaml": _SPEC}))
    agents.create_user_agent(chosen_id, "chosen", f"{chosen_id}/bundle", owner=OWNER)
    before = {item.id for item in agents.list_project_agents(OWNER, project_id).data}
    owner = _caller(factory, project_id)

    role = _role(factory, owner, "QA", agent_id=chosen_id)
    assert role["agent_id"] == chosen_id
    chosen = agents.get_for_factory(chosen_id)
    assert chosen is not None and chosen.project_id is None
    # No copy was made: the project holds the same agents as before.
    assert {item.id for item in agents.list_project_agents(OWNER, project_id).data} == before
    personal = {item.id for item in agents.list_user_agents(OWNER).data}
    assert chosen_id in personal


def test_a_rejected_create_allocates_no_agent_and_a_failed_one_rolls_back(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A create the store is sure to refuse spends no bundle copy, and one that
    fails after validation persists neither its role nor its agent row."""
    factory, project_id, agents, artifacts, default = board
    owner = _caller(factory, project_id)
    first = _role(factory, owner, "PM")
    before = {item.id for item in agents.list_project_agents(OWNER, project_id).data}
    recorder = _CountingArtifacts(artifacts)
    factory.artifact_store = recorder
    source = agents.get(default)
    assert source is not None

    def _project_agents() -> set[str]:
        return {item.id for item in agents.list_project_agents(OWNER, project_id).data}

    # The reserved Lead name, a duplicate name and a full project are all refused
    # before the default's bundle is even read: no copy, no agent row.
    with pytest.raises(OmnigentError) as reserved:
        _role(factory, owner, "Lead")
    assert reserved.value.code == ErrorCode.INVALID_INPUT
    with pytest.raises(OmnigentError) as duplicate:
        _role(factory, owner, "pm")
    assert duplicate.value.code == ErrorCode.ALREADY_EXISTS

    # A create that fails after validation — inside the write transaction, past
    # the locked checks — persists neither its role nor its agent row; only its
    # bundle copy stays behind, which nothing references.
    from omnigent.factory import identity_store

    def refuse(session: Any) -> None:
        raise RuntimeError("forced failure past the checks")

    monkeypatch.setattr(identity_store, "flush_envelope_rows", refuse)
    with pytest.raises(RuntimeError, match="forced failure"):
        _role(factory, owner, "Broken")
    monkeypatch.undo()
    names = {identity.name for identity in factory.identities.list_identities(project_id).items}
    assert "Broken" not in names
    assert _project_agents() == before
    assert recorder.reads[source.bundle_location] == 1  # the failed create did read
    assert sum(recorder.puts.values()) == 1  # and copy, before its row rolled back

    # So does a full project: no slot, no copy, no agent row.
    remaining = IDENTITY_MAX_COUNT - 1  # PM holds a slot; the Lead's doesn't count
    for i in range(remaining):
        _role(factory, owner, f"Fill {i}")
    with pytest.raises(OmnigentError) as full:
        _role(factory, owner, "Overflow")
    assert full.value.code == ErrorCode.INVALID_INPUT and "at most" in str(full.value)
    # One read and one copy per accepted create; the refused ones spent none.
    assert recorder.reads[source.bundle_location] == remaining + 1
    assert sum(recorder.puts.values()) == remaining + 1
    filled = _project_agents()
    assert len(filled) == len(before) + remaining
    personal = {item.id for item in agents.list_user_agents(OWNER).data}
    assert not (filled - before) & personal
    # Nothing else was disturbed.
    assert agents.get(default) is not None
    assert agents.get(first["agent_id"]) is not None


def test_a_deleted_roles_agent_stays_for_its_sessions(board: Any) -> None:
    """A role's sessions outlive it, so its minted agent stays with them."""
    factory, project_id, agents, _artifacts, default = board
    owner = _caller(factory, project_id)
    pm, qa = _role(factory, owner, "PM"), _role(factory, owner, "QA")
    conversations = factory.conversation_store
    assert conversations is not None
    session = conversations.create_conversation(agent_id=pm["agent_id"], project_id=project_id)

    identities.delete_identity(factory, owner, pm["id"])
    # The agent a surviving session runs, the default and a sibling's copy stay.
    assert agents.get(pm["agent_id"]) is not None
    assert conversations.get_conversation(session.id) is not None
    assert agents.get(default) is not None
    assert agents.get(qa["agent_id"]) is not None
    # It stays a project agent the owner's own lists keep out.
    assert agents.get_for_factory(pm["agent_id"]).project_id == project_id
    personal = {item.id for item in agents.list_user_agents(OWNER).data}
    assert pm["agent_id"] not in personal


def test_a_released_agent_stays_with_the_project(board: Any) -> None:
    """Replacing a role's agent leaves the minted one behind, and clearing —
    "Project default" — returns the role to that same copy, since its id is
    the role's own, so a role that ever had one keeps having one."""
    factory, project_id, agents, artifacts, _default = board
    owner = _caller(factory, project_id)
    role = _role(factory, owner, "PM")
    chosen_id = uuid.uuid4().hex
    artifacts.put(f"{chosen_id}/bundle", bundle_files({"config.yaml": _SPEC}))
    agents.create_user_agent(chosen_id, "chosen", f"{chosen_id}/bundle", owner=OWNER)

    replaced = identities.update_identity(factory, owner, role["id"], agent_id=chosen_id)
    assert replaced["agent_id"] == chosen_id
    assert agents.get(role["agent_id"]) is not None

    cleared_role = _role(factory, owner, "QA")
    cleared = identities.update_identity(factory, owner, cleared_role["id"], agent_id=None)
    # The reset points the role back at the copy it derives, which is the one
    # creation minted for it, and it reads as the project's default again.
    assert cleared["agent_id"] == cleared_role["agent_id"]
    assert cleared["agent_is_role_copy"] is True
    assert agents.get(cleared_role["agent_id"]) is not None
    personal = {item.id for item in agents.list_user_agents(OWNER).data}
    assert not {role["agent_id"], cleared_role["agent_id"]} & personal


def test_an_operator_default_with_settings_of_its_own_is_not_copied(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A default whose copy would load differently stays shared, by reference."""
    factory, project_id, agents, artifacts, _default = board
    monkeypatch.setenv("ROLE_AGENT_TEST_KEY", "sk-secret")
    interpolating = uuid.uuid4().hex
    artifacts.put(
        f"{interpolating}/bundle",
        bundle_files(
            {
                "config.yaml": (
                    b"spec_version: 1\nname: secrets-default\n"
                    b"executor:\n  config:\n    harness: codex-native\n"
                    b"llm:\n  model: openai/gpt-4o\n"
                    b"  connection:\n    api_key: ${ROLE_AGENT_TEST_KEY}\n"
                )
            }
        ),
    )
    agents.create(interpolating, "secrets-default", f"{interpolating}/bundle")
    guarded = uuid.uuid4().hex
    artifacts.put(
        f"{guarded}/bundle",
        bundle_files(
            {
                "config.yaml": (
                    b"spec_version: 1\nname: guarded-default\n"
                    b"executor:\n  config:\n    harness: claude-native\n"
                    b"guardrails:\n  policies:\n    check:\n"
                    b"      type: function\n      on: [request]\n"
                    b"      function: myorg.policies.check\n"
                )
            }
        ),
    )
    agents.create(guarded, "guarded-default", f"{guarded}/bundle")

    projects = SqlAlchemyProjectStore(db_uri)
    for default, name in ((interpolating, "PM"), (guarded, "QA")):
        updated = projects.update(project_id, user_id=OWNER, config={"agent_id": default})
        assert updated is not None
        role = _role(factory, _caller(factory, project_id), name)
        identity = factory.identities.get_identity(project_id, role["id"])
        assert identity is not None and identity.agent_id is None
        project = factory.project(project_id)
        assert project is not None
        # No copy was made: the role carries no agent of its own and launches on
        # the project's default, which still names the operator agent itself.
        start, agent = factory.identity_session_settings(project, role["id"], explicit=set())
        assert "agent_id" not in start.fields
        assert agent is not None and agent.id == default

    inherited = factory.identities.create_identity(
        project_id, actor_user_id=OWNER, name="Inherited"
    )
    source = agents.get(_default)
    assert source is not None
    old_copy = mint_role_copy(
        factory,
        project,
        source,
        native_copy_id(project_id, inherited.id, CLAUDE_NATIVE_AGENT_NAME),
    )
    assert old_copy is not None
    factory.identities.update_identity(
        project_id, inherited.id, actor_user_id=OWNER, agent_id=old_copy.id
    )
    updated = projects.update(
        project_id,
        user_id=OWNER,
        config={"agent_id": interpolating, "model": "project-model", "effort": "high"},
    )
    assert updated is not None
    start, agent = factory.identity_session_settings(
        updated, inherited.id, explicit=set(), validate_own_agent=True
    )
    assert agent is not None and agent.id == interpolating
    assert start.fields["model_override"] == "project-model"
    assert start.fields["reasoning_effort"] == "high"
    assert start.project_agent_harness == "codex-native"
    shared_copy = mint_role_copy(
        factory,
        updated,
        agent,
        role_agent_id(current_workspace_id(), project_id, inherited.id, agent.id),
    )
    assert shared_copy is None
    with recorded_statements(db_uri) as statements:
        repeated, again = factory.identity_session_settings(
            updated, inherited.id, explicit=set(), validate_own_agent=True, prepared=start
        )
    assert sum("FROM agents" in sql for sql in statements) == 1
    assert again is not None and again.id == interpolating
    assert repeated.fields == start.fields


def test_a_fork_of_a_role_agent_is_the_owners_own_once_promoted(board: Any) -> None:
    """Forking a role's agent makes a project agent of it, ordinary in every way:
    out of the owner's personal list while it stays in the project, back in once
    promoted, and copied with its source's description, like any fork."""
    factory, project_id, agents, _artifacts, _default = board
    owner = _caller(factory, project_id)
    pm = _role(factory, owner, "PM")
    minted = agents.get_for_factory(pm["agent_id"])
    assert minted is not None
    view = project_agents.fork_agent(factory, owner, pm["agent_id"], name=None)
    forked = agents.get_for_factory(view["id"])
    assert forked is not None
    assert forked.project_id == project_id and forked.description == minted.description
    # Both stay out of the owner's own list while they belong to the project.
    personal = {item.id for item in agents.list_user_agents(OWNER).data}
    assert forked.id not in personal and pm["agent_id"] not in personal

    # A role may run the fork, and releasing it, or deleting the role, keeps it.
    other = _role(factory, owner, "QA")
    chosen = identities.update_identity(factory, owner, other["id"], agent_id=forked.id)
    assert chosen["agent_id"] == forked.id
    cleared = identities.update_identity(factory, owner, other["id"], agent_id=None)
    # The release is "Project default": the role goes back to its own copy,
    # not to sharing the fork it had chosen.
    assert cleared["agent_id"] != forked.id
    assert cleared["agent_is_role_copy"] is True
    identities.delete_identity(factory, owner, other["id"])
    identities.delete_identity(factory, owner, pm["id"])
    assert agents.get(forked.id) is not None
    # Promoting returns the fork to the owner's own list; it stays usable by any
    # project.
    promoted = project_agents.promote_agent(factory, owner, forked.id)
    assert promoted["project_id"] is None
    personal = {item.id for item in agents.list_user_agents(OWNER).data}
    assert forked.id in personal


class _PausingInserts:
    """An agent store whose first project-agent insert waits for a release,
    between a mint's existence check and its insert."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._paused_once = threading.Event()
        self.waiting = threading.Event()
        self.gate = threading.Event()

    def create_project_agent(self, *args: Any, **kwargs: Any):
        if not self._paused_once.is_set():
            # Only the first insert pauses; the racer passes straight through.
            self._paused_once.set()
            self.waiting.set()
            assert self.gate.wait(timeout=30), "nothing released the paused insert"
        return self._inner.create_project_agent(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_concurrent_resets_share_the_one_copy(board: Any) -> None:
    """Two resets racing from no copy of the current default both end with the
    role on that copy: the loser of the insert reloads the winner's row, not
    plain inheritance."""
    factory, project_id, agents, artifacts, default = board
    owner = _caller(factory, project_id)
    chosen_id = uuid.uuid4().hex
    artifacts.put(f"{chosen_id}/bundle", bundle_files({"config.yaml": _SPEC}))
    agents.create_user_agent(chosen_id, "chosen", f"{chosen_id}/bundle", owner=OWNER)
    # The role is created with its choice, so no copy of the current default
    # has ever been minted for it: both resets must mint one.
    role = identities.create_identity(factory, owner, name="QA", agent_id=chosen_id)
    assert role is not None and role["agent_id"] == chosen_id
    derived = role_agent_id(current_workspace_id(), project_id, identity_key(role["id"]), default)
    assert agents.get(derived) is None

    pausing = _PausingInserts(agents)
    factory.agent_store = pausing
    resets: dict[str, str | None] = {}

    def reset(mark: str) -> None:
        try:
            cleared = identities.update_identity(factory, owner, role["id"], agent_id=None)
            resets[mark] = cleared["agent_id"] if cleared else None
        except Exception as exc:
            resets[mark] = f"error: {exc}"

    first = threading.Thread(target=reset, args=("first",))
    first.start()
    # The first reset is paused between its existence check and its insert.
    assert pausing.waiting.wait(timeout=30)
    second = threading.Thread(target=reset, args=("second",))
    second.start()
    second.join(timeout=30)
    assert not second.is_alive()
    # The second reset minted the copy and pointed the role at it.
    assert resets["second"] is not None and resets["second"] != chosen_id
    pausing.gate.set()
    first.join(timeout=30)
    assert not first.is_alive()

    # Both resets ended with the role on the one copy, and it is the role's
    # own: exactly one row, project-scoped, reading as the default.
    assert resets["first"] is not None and resets["first"] == resets["second"]
    stored = factory.identities.get_identity(project_id, role["id"])
    assert stored is not None and stored.agent_id == resets["second"]
    copies = [
        agent
        for agent in agents.list_project_agents(OWNER, project_id).data
        if agent.id == resets["second"]
    ]
    assert len(copies) == 1 and copies[0].id == derived
    from omnigent.factory.identities import agent_is_role_copy

    assert agent_is_role_copy(factory.project(project_id), stored) is True


class _PausableArtifacts:
    """An artifact store whose reads of one location wait for a release."""

    def __init__(self, inner: LocalArtifactStore, location: str) -> None:
        self._inner = inner
        self._location = location
        self.waiting = threading.Event()
        self.gate = threading.Event()

    def get(self, key: str) -> bytes:
        if key == self._location:
            self.waiting.set()
            self.gate.wait()
        return self._inner.get(key)

    def put(self, key: str, data: bytes) -> None:
        self._inner.put(key, data)


def test_a_lead_claim_yields_to_a_concurrent_choice(board: Any) -> None:
    """The Lead's mint lands only while no agent was chosen meanwhile."""
    factory, project_id, agents, artifacts, default = board
    source = agents.get(default)
    assert source is not None
    pausable = _PausableArtifacts(artifacts, source.bundle_location)
    factory.artifact_store = pausable
    minting = threading.Thread(
        target=mint_lead_agent, args=(factory, factory.project(project_id), OWNER)
    )
    minting.start()
    # Wait until the mint is inside its bundle read, past its Lead read.
    assert pausable.waiting.wait(timeout=30)
    chosen = _agent(agents, artifacts, "chosen-by-owner")
    # While the mint waits, the owner picks an agent for the Lead in person.
    picked = factory.identities.update_identity(
        project_id, LEAD_IDENTITY_UUID, actor_user_id=OWNER, agent_id=chosen
    )
    assert picked is not None and picked.agent_id == chosen
    pausable.gate.set()
    minting.join(timeout=30)
    assert not minting.is_alive()

    lead = factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.agent_id == chosen
    # The unused mint stays as a retained project agent, out of the owner's list.
    retained = {
        agent.id
        for agent in agents.list_project_agents(OWNER, project_id).data
        if agent.id != chosen
    }
    assert len(retained) == 1
    personal = {agent.id for agent in agents.list_user_agents(OWNER).data}
    assert not retained & personal


class _CountingArtifacts:
    """An artifact store that counts each location's reads and writes."""

    def __init__(self, inner: LocalArtifactStore) -> None:
        self._inner = inner
        self.reads: Counter[str] = Counter()
        self.puts: Counter[str] = Counter()

    def get(self, key: str) -> bytes:
        self.reads[key] += 1
        return self._inner.get(key)

    def put(self, key: str, data: bytes) -> None:
        self.puts[key] += 1
        self._inner.put(key, data)


def test_minting_reads_the_default_bundle_once(board: Any) -> None:
    """One read serves the compatibility check and the copy: creation is a hot path."""
    factory, project_id, agents, artifacts, default = board
    recorder = _CountingArtifacts(artifacts)
    factory.artifact_store = recorder
    role = _role(factory, _caller(factory, project_id), "PM")
    assert role["agent_id"] is not None
    source = agents.get(default)
    assert source is not None
    assert recorder.reads[source.bundle_location] == 1


def test_a_skillful_operator_default_is_copied(board: Any, db_uri: str) -> None:
    """Skills, in a default and its sub-agents, don't keep a safe copy from landing."""
    factory, project_id, agents, artifacts, _default = board
    default = uuid.uuid4().hex
    artifacts.put(
        f"{default}/bundle",
        bundle_files(
            {
                "config.yaml": (
                    b"spec_version: 1\nname: skillful-default\n"
                    b"executor:\n  config:\n    harness: claude-native\n"
                ),
                "skills/demo/SKILL.md": (
                    b"---\nname: demo\ndescription: Demo skill.\n---\n\nRun the demo.\n"
                ),
                "agents/helper/config.yaml": (
                    b"spec_version: 1\nname: helper\n"
                    b"executor:\n  config:\n    harness: claude-native\n"
                ),
                "agents/helper/skills/nested/SKILL.md": (
                    b"---\nname: nested\ndescription: Nested skill.\n---\n\nHelp inside.\n"
                ),
            }
        ),
    )
    agents.create(default, "skillful-default", f"{default}/bundle")
    updated = SqlAlchemyProjectStore(db_uri).update(
        project_id, user_id=OWNER, config={"agent_id": default}
    )
    assert updated is not None

    role = _role(factory, _caller(factory, project_id), "PM")
    identity = factory.identities.get_identity(project_id, role["id"])
    assert identity is not None and identity.agent_id is not None
    copied = agents.get_for_factory(identity.agent_id)
    assert copied is not None
    spec = factory.agent_cache.load_spec(copied.id, copied.bundle_location)
    assert [skill.name for skill in spec.skills] == ["demo"]
    assert [skill.name for skill in spec.sub_agents[0].skills] == ["nested"]
    # The copy carries the same skills, in the default and its sub-agent, that
    # the operator default does. (Each load roots its skills at its own
    # extraction directory, so directories are not compared across loads; the
    # mint itself compares both provenances over one extraction.)
    source = agents.get(default)
    assert source is not None
    source_spec = factory.agent_cache.load_spec(source.id, source.bundle_location, expand_env=True)

    def carried(agent_spec: Any) -> list[tuple[str, str, str]]:
        return [(s.name, s.description, s.content) for s in agent_spec.skills]

    assert carried(spec) == carried(source_spec)
    assert carried(spec.sub_agents[0]) == carried(source_spec.sub_agents[0])


def test_a_role_claims_its_copy_of_a_native_default_once(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no project default, a role's copy of a native default is minted once,
    claimed while the role is still unclaimed, and yields to a choice made meanwhile."""
    factory, project_id, agents, artifacts, _default = board
    unnamed = SqlAlchemyProjectStore(db_uri).update(
        project_id, user_id=OWNER, config={"workspace": "/work/p"}
    )
    assert unnamed is not None and "agent_id" not in unnamed.config
    owner = _caller(factory, project_id)
    # Seeding names a native default's row by its built-in id, which the copy derives from.
    native_id = builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    artifacts.put(f"{native_id}/bundle", bundle_files({"config.yaml": _SPEC}))
    agents.create(native_id, CLAUDE_NATIVE_AGENT_NAME, f"{native_id}/bundle")
    native = agents.get(native_id)
    assert native is not None and native.operator_authored
    project = factory.project(project_id)
    assert project is not None

    pm = _role(factory, owner, "PM")
    assert pm["agent_id"] is None
    first = mint_role_copy(
        factory, project, native, native_copy_id(project_id, pm["id"], CLAUDE_NATIVE_AGENT_NAME)
    )
    again = mint_role_copy(
        factory, project, native, native_copy_id(project_id, pm["id"], CLAUDE_NATIVE_AGENT_NAME)
    )
    assert first is not None and again is not None and first.id == again.id
    assert first.id == native_copy_id(project_id, pm["id"], CLAUDE_NATIVE_AGENT_NAME)
    assert first.project_id == project_id and first.name == CLAUDE_NATIVE_AGENT_NAME
    claimed = factory.identities.claim_role_agent(
        project_id, pm["id"], expected_agent_id=None, agent_id=first.id
    )
    assert claimed is not None and claimed.agent_id == first.id
    # A start that read the role before this claim finds its copy already claimed.
    raced = factory.identities.claim_role_agent(
        project_id, pm["id"], expected_agent_id=None, agent_id=again.id
    )
    assert raced is not None and raced.agent_id == first.id
    stored = factory.identities.get_identity(project_id, pm["id"])
    assert stored is not None and identities.agent_is_role_copy(project, stored)
    assert first.id not in {item.id for item in agents.list_user_agents(OWNER).data}

    # An owner's choice made while the role's copy is in flight stands.
    chosen_id = uuid.uuid4().hex
    artifacts.put(f"{chosen_id}/bundle", bundle_files({"config.yaml": _SPEC}))
    agents.create_user_agent(chosen_id, "chosen", f"{chosen_id}/bundle", owner=OWNER)
    qa = _role(factory, owner, "QA")
    identities.update_identity(factory, owner, qa["id"], agent_id=chosen_id)
    qa_copy = mint_role_copy(
        factory, project, native, native_copy_id(project_id, qa["id"], CLAUDE_NATIVE_AGENT_NAME)
    )
    assert qa_copy is not None
    lost = factory.identities.claim_role_agent(
        project_id, qa["id"], expected_agent_id=None, agent_id=qa_copy.id
    )
    assert lost is not None and lost.agent_id == chosen_id

    # An uncopyable default is not copied: the role keeps running it by reference.
    reviewer = _role(factory, owner, "Reviewer")
    monkeypatch.setattr(role_agents, "_loads_like_the_copy", lambda bundle: False)
    assert (
        mint_role_copy(
            factory,
            project,
            native,
            native_copy_id(project_id, reviewer["id"], CLAUDE_NATIVE_AGENT_NAME),
        )
        is None
    )
    assert (
        agents.get_for_factory(
            native_copy_id(project_id, reviewer["id"], CLAUDE_NATIVE_AGENT_NAME)
        )
        is None
    )


def test_an_automatic_native_copy_never_has_a_named_copys_id() -> None:
    """A role's copy of a named default that is a native agent keeps the named copy's
    id, so the id alone tells an automatic copy from a copy of a named default."""
    project_id, identity_id = uuid.uuid4().hex, uuid.uuid4().hex
    named_id = role_agent_id(
        current_workspace_id(), project_id, identity_id, builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    )
    automatic_id = native_copy_id(project_id, identity_id, CLAUDE_NATIVE_AGENT_NAME)
    assert automatic_id != named_id
    assert native_role_copy_source(SimpleNamespace(id=project_id), identity_id, named_id) is None
