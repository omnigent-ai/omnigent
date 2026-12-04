"""Identity defaults preserve overrides without treating sandbox choices as hosts."""

from omnigent.factory.session_overlay import with_project_defaults


def test_managed_defaults_drop_only_project_placement() -> None:
    config = {
        "host_id": "saved-host",
        "workspace": "/work/project",
        "use_worktree": True,
        "base_branch": "main",
        "model": "project-model",
    }
    overrides = {"workspace": "/work/identity", "model": "identity-model"}
    assert with_project_defaults(overrides, config, managed=True) == overrides
    assert config["host_id"] == "saved-host" and config["use_worktree"] is True
    assert overrides == {"workspace": "/work/identity", "model": "identity-model"}


def test_identity_placement_overrides_sandbox_project_defaults() -> None:
    config = {"host_id": "__sandbox__", "use_worktree": True}
    assert with_project_defaults({}, config) == {}
    assert with_project_defaults({"host_id": "identity-host"}, config) == {
        "host_id": "identity-host",
        "use_worktree": True,
    }
    # An explicit identity request still reaches normal worktree validation.
    assert with_project_defaults({"use_worktree": True}, config) == {"use_worktree": True}
    assert config == {"host_id": "__sandbox__", "use_worktree": True}
