"""Real Factory and policy state for automation consent at harness boundaries."""

from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.runtime.policies.builder import build_policy_engine
from omnigent.spec.parser import parse
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


@contextmanager
def automation_delete_review(
    db_uri: str,
    root: Path,
    *,
    harness: str,
    lead: bool,
    role: bool = False,
    own: bool = True,
    factory_on: bool = True,
):
    """Supply a real policy engine and a stored task that skips approval."""
    owner = "owner@example.com"
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: factory_on,
        access_provider=SqlProjectShareProvider(db_uri),
        register_session_delete_hook=False,
    )
    try:
        project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Automation project", owner)
        factory.settings.update(project.id, actor_user_id=owner, changes={"enabled": True})
        conversations = SqlAlchemyConversationStore(db_uri)
        agent_id = uuid4().hex
        identity = (
            factory.identities.create_identity(
                project.id, actor_user_id=owner, name="Worker", agent_id=agent_id
            )
            if role
            else None
        )
        source = conversations.create_conversation(
            agent_id=agent_id,
            project_id=project.id,
            harness_override=harness,
            labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
            if lead
            else {PROJECT_IDENTITY_LABEL_KEY: identity.id}
            if identity is not None
            else {},
            terminal_launch_args=["--permission-mode", "default"],
        )
        if identity is not None:
            factory.identities.set_active_session(project.id, identity.id, source.id)
        factory.scheduled_task_store = tasks = SqlAlchemyScheduledTaskStore(db_uri)
        task = tasks.create(
            uuid4().hex,
            "Saved work",
            "Review results",
            "FREQ=HOURLY",
            owner,
            uuid4().hex,
            "UTC",
            project_id=project.id,
            session_mode="continue",
            session_id=source.id if role and own else uuid4().hex,
            permission_mode="bypassPermissions",
        )
        (root / "config.yaml").write_text("spec_version: 1\nname: scheduler\n")
        engine = build_policy_engine(
            spec=parse(root),
            conversation_id=source.id,
            conversation_store=conversations,
            automation_factory=factory,
            automation_owner=owner,
            native_tool_hook=harness == "claude-native",
        )
        yield engine, task
    finally:
        factory.close()
