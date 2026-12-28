"""The CI pre-commit runner must keep every configured hook."""

from pathlib import Path

from dev.lint.run_precommit_ci import (
    configured_hook_ids,
    link_tool_directories,
    partition_hooks,
)


def test_partition_covers_every_configured_hook() -> None:
    hook_ids = configured_hook_ids()
    writers, groups, leftover, hygiene = partition_hooks(hook_ids)
    covered = list(writers)
    covered.extend(hook_id for group in groups.values() for hook_id in group)
    covered.extend(leftover)
    covered.extend(hygiene)
    assert covered
    assert sorted(covered) == sorted(hook_ids)
    assert len(covered) == len(set(covered))
    assert "web-prettier" in writers
    assert "web-tsc" in groups["web-tsc"]


def test_unknown_hook_is_kept_in_leftover() -> None:
    writers, groups, leftover, hygiene = partition_hooks(
        ["web-tsc", "web-prettier", "brand-new-hook", "check-yaml"]
    )
    assert writers == ["web-prettier"]
    assert groups["web-tsc"] == ["web-tsc"]
    assert leftover == ["brand-new-hook"]
    assert hygiene == ["check-yaml"]


def test_writer_checkout_reuses_installed_tools(tmp_path: Path) -> None:
    source = tmp_path / "src"
    destination = tmp_path / "dest"
    (source / ".venv" / "bin").mkdir(parents=True)
    (source / "web" / "node_modules" / ".bin").mkdir(parents=True)
    destination.mkdir()

    link_tool_directories(source, destination)

    assert (destination / ".venv").resolve() == (source / ".venv").resolve()
    assert (destination / "web" / "node_modules").resolve() == (
        source / "web" / "node_modules"
    ).resolve()


def test_lint_workflow_runs_the_parallel_precommit_runner() -> None:
    workflow = Path(".github/workflows/lint.yml").read_text()
    assert "python dev/lint/run_precommit_ci.py" in workflow
    assert "pre-commit run --all-files --show-diff-on-failure" not in workflow
