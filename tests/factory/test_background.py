"""Background principal boundaries without a worker or transport."""

from contextlib import contextmanager, nullcontext, suppress

import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeWorkspaceError
from omnigent.factory import background


@pytest.mark.parametrize(
    "phase",
    [
        "create",
        "enter",
        "body",
        "exit",
        "workspace",
        "suppress-body",
        "suppress-workspace",
        "create-other",
        "enter-other",
    ],
)
def test_background_provider_contains_only_entry_outages(phase: str) -> None:
    """Provider entry outages are reclassified; body failures and workspace changes propagate."""
    failure = (
        LookupError("unrelated provider error")
        if phase.endswith("-other")
        else EnvelopeCipherUnavailableError("service details")
    )

    @contextmanager
    def scope(workspace):
        assert current_workspace_id() == workspace
        if phase.startswith("enter"):
            raise failure
        with suppress(RuntimeError) if phase.startswith("suppress-") else nullcontext():
            with workspace_scope(
                workspace + 1 if phase in {"workspace", "suppress-workspace"} else workspace
            ):
                yield
        if phase == "exit":
            raise failure

    def provider(workspace):
        if phase.startswith("create"):
            raise failure
        return scope(workspace)

    background.set_background_scope(provider)
    try:
        expected: type[Exception] = (
            background.BackgroundScopeUnavailableError
            if phase in {"create", "enter"}
            else EnvelopeWorkspaceError
            if phase in {"workspace", "suppress-workspace"}
            else EnvelopeCipherUnavailableError
        )
        if phase.endswith("-other"):
            expected = LookupError
        with workspace_scope(19):
            with pytest.raises(expected) as caught:
                with background.background_scope(7):
                    assert current_workspace_id() == 7
                    if phase in {"body", "suppress-body"}:
                        raise failure
            assert current_workspace_id() == 19
        if phase in {"body", "exit", "suppress-body", "create-other", "enter-other"}:
            assert caught.value is failure
    finally:
        background.set_background_scope(None)
    with workspace_scope(19):
        with background.background_scope(7):
            assert current_workspace_id() == 7
        assert current_workspace_id() == 19
