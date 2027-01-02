"""Exercise dependency selection on real Git merges and its workflow consumers."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.scripts.test_merge_ready_compute_gate import (
    _parse_github_output,
)
from tests.scripts.test_merge_ready_compute_gate import (
    _run as _run_compute_gate,
)

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github/scripts/ci"
OMNIDEV = "dev/omnidev/Cargo.lock"
SIDECAR = "tests/codex_parity/sidecar/Cargo.lock"
HOOKS = ".pre-commit-config.yaml"


def test_merge_gate_skip_membership_with_a_large_check_list():
    """A matching check stays skippable when the list exceeds the pipe buffer."""
    subprocess.run(
        [
            "bash",
            "-e",
            "-o",
            "pipefail",
            "-c",
            'source "$1"; printf -v padding "%100000s" ""; ALLOW_SKIP+=("$padding"); '
            'is_allow_skip "Pytest (inner-rest)"; ! is_allow_skip "unknown check"',
            "bash",
            str(ROOT / ".github/scripts/merge-ready/required.sh"),
        ],
        check=True,
    )


@pytest.fixture
def scope_module():
    spec = importlib.util.spec_from_file_location("dependency_scope", CI / "dependency_scope.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ECOSYSTEM_CHANGES = {
    "uv": ("python", {"uv.lock": ("version = 1\n", "version = 2\n")}),
    "npm": (
        "javascript",
        {
            "web/package.json": (
                '{"dependencies":{"pkg":"^1.0.0"}}',
                '{"dependencies":{"pkg":"^1.0.1"}}',
            ),
            "pnpm-lock.yaml": ("before", "after"),
        },
    ),
    "github-actions": (
        "actions",
        {
            ".github/workflows/ci.yml": (
                "steps:\n  - uses: actions/checkout@" + "a" * 40 + " # v6\n",
                "steps:\n  - uses: actions/checkout@" + "b" * 40 + " # v7\n",
            )
        },
    ),
    "cargo": (
        "omnidev",
        {
            "dev/omnidev/Cargo.toml": (
                '[dependencies]\ntokio = "1.0.0"\n',
                '[dependencies]\ntokio = "1.0.1"\n',
            ),
            OMNIDEV: ("before", "after"),
        },
    ),
    "gradle": (
        "android",
        {
            "web/android/gradle/libs.versions.toml": (
                '[versions]\nagp = "9.1.1"',
                '[versions]\nagp = "9.4.1"',
            )
        },
    ),
    "bundler": ("ios", {"web/ios/Gemfile.lock": ("old fastlane lock", "new fastlane lock")}),
    "docker": (
        "docker",
        {
            "deploy/docker/Dockerfile": (
                "FROM python:3.12-slim\nRUN python --version\n",
                "FROM python:3.13-slim\nRUN python --version\n",
            )
        },
    ),
    "pre-commit": (
        "hooks",
        {
            HOOKS: (
                "repos:\n  - repo: https://example.test/hooks\n    rev: v1.0.0\n",
                "repos:\n  - repo: https://example.test/hooks\n    rev: v1.0.1\n",
            )
        },
    ),
}


def test_every_configured_ecosystem_has_a_dependency_profile():
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
    assert {update["package-ecosystem"] for update in config["updates"]} == set(ECOSYSTEM_CHANGES)


@pytest.mark.parametrize("ecosystem", ECOSYSTEM_CHANGES)
def test_each_ecosystem_selects_focused_coverage_from_a_real_merge(
    tmp_path, merged_repo, scope_module, ecosystem
):
    repo, git = merged_repo
    expected, changes = ECOSYSTEM_CHANGES[ecosystem]
    git("checkout", "main")
    for name, (before, _after) in changes.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(before)
    git("add", ".")
    git("commit", "-qm", "fixture baseline")
    git("checkout", "dependency")
    git("merge", "--ff-only", "main")
    for name, (_before, after) in changes.items():
        (repo / name).write_text(after)
    git("add", ".")
    git("commit", "-qm", "dependency update")
    head = git("rev-parse", "HEAD")
    git("checkout", "main")
    git("merge", "--no-ff", "-qm", "test merge", "dependency")
    selection = run_selection(tmp_path, repo, head, git("rev-parse", "HEAD"))
    assert selection["dependency"] == "true", selection
    assert selection["reason"] == f"Dependency scopes: {expected}"
    assert selection["database"] == str(ecosystem in {"uv", "github-actions"}).lower()
    assert selection["backend"] == str(ecosystem in {"uv", "github-actions"}).lower()
    assert selection["windows"] == selection["backend"]
    assert selection["ios"] == str(ecosystem == "bundler").lower()
    assert selection["web"] == str(ecosystem in {"npm", "github-actions"}).lower()
    assert (
        selection["docker"] == str(ecosystem in {"uv", "npm", "github-actions", "docker"}).lower()
    )
    groups = {row["group"] for row in json.loads(selection["python_matrix"])["include"]}
    assert ("runtime-core" in groups) == (ecosystem in {"uv", "github-actions"})
    expected_groups = scope_module.expand_shards(_pytest_matrix())
    assert json.loads(selection["python_matrix"])["include"] == (
        expected_groups if ecosystem in {"uv", "github-actions"} else []
    )


@pytest.mark.parametrize(
    "path,before,after",
    [
        (
            "web/package.json",
            '{"dependencies":{"pkg":"1"},"scripts":{"build":"vite"}}',
            '{"dependencies":{"pkg":"2"},"scripts":{"build":"vite build"}}',
        ),
        (
            "pyproject.toml",
            '[project]\ndependencies=["pkg>=1"]\n[project.scripts]\nomni="pkg:main"',
            '[project]\ndependencies=["pkg>=2"]\n[project.scripts]\nomni="pkg:other"',
        ),
        (
            "dev/omnidev/Cargo.toml",
            '[dependencies]\ntokio={version="1",features=["fs"]}',
            '[dependencies]\ntokio={version="2",features=["process"]}',
        ),
        (
            HOOKS,
            "repos:\n  - repo: https://example.test/a\n    rev: v1",
            "repos:\n  - repo: https://example.test/b\n    rev: v2",
        ),
        (
            ".github/workflows/ci.yml",
            "steps:\n  - uses: actions/checkout@v6\n  - run: echo one",
            "steps:\n  - uses: actions/checkout@v7\n  - run: echo two",
        ),
        (
            "deploy/docker/Dockerfile",
            "FROM python:3.12\nRUN python --version",
            "FROM python:3.13\nRUN python -V",
        ),
    ],
)
def test_configuration_changes_keep_full_coverage(scope_module, path, before, after):
    selection = scope_module.select_scope(
        [{"filename": path, "status": "modified"}], read=lambda _: (before, after)
    )
    assert selection["dependency"] == "false"
    assert selection["ui"] == "full"
    assert (
        selection["database"]
        == str(path in {"pyproject.toml", ".github/workflows/ci.yml"}).lower()
    )
    assert json.loads(selection["python_matrix"])["include"] == scope_module.expand_shards(
        _pytest_matrix()
    )


@pytest.mark.parametrize(
    "path",
    [
        "omnigent/stores/host_store.py",
        "omnigent/connections/github/__init__.py",
        "omnigent/server/accounts_store.py",
        "omnigent/server/device_grant_store.py",
        "omnigent/factory/file_folders.py",
        "omnigent/factory/file_lifecycle.py",
        "tests/_helpers/factory_files.py",
        "omnigent/server/host_session_recovery.py",
        "omnigent/server/journal_markers.py",
        "omnigent/server/routes/_sessions/helpers.py",
        "omnigent/server/session_families.py",
        "omnigent/server/session_live_state.py",
        "omnigent/util/uuid.py",
        "omnigent/entities/comment.py",
        "omnigent/db/db_models.py",
        "omnigent/db/migrations/versions/new_migration.py",
        "omnigent/db/alembic.ini",
        "omnigent/db/utils.py",
        "tests/stores/test_host_store.py",
        "tests/db/test_utils.py",
        "tests/factory/test_ticket_journeys.py",
        "tests/conftest.py",
        "deploy/cockroachdb/docker-compose.yml",
        ".github/workflows/ci.yml",
        ".github/scripts/ci/dependency_scope.py",
        ".github/scripts/ci/require_results.py",
        ".github/actions/dependency-ci-scope/action.yml",
        ".github/actions/setup-uv/action.yml",
        ".python-version",
        "uv.lock",
        "pyproject.toml",
    ],
)
def test_database_paths_run_dialect_lanes(scope_module, path):
    selection = scope_module.select_scope([{"filename": path, "status": "modified"}])
    assert selection["database"] == "true"


@pytest.mark.parametrize(
    "path",
    [
        "omnigent/factory/beta/store.py",
        "tests/factory/test_beta_store.py",
        "tests/factory/test_beta_kpis.py",
        "tests/factory/conftest.py",
        "tests/factory/_beta_helpers.py",
        "tests/factory/test_mysql_index_hints.py",
    ],
)
def test_beta_paths_run_only_postgres_and_mysql(scope_module, path):
    selection = scope_module.select_scope([{"filename": path, "status": "modified"}])
    assert selection["database"] == "false"
    assert selection["beta_database"] == "true"


@pytest.mark.parametrize(
    "files,reason",
    [
        ([], ""),
        ([], "Full run"),
        ([{"filename": "README.md", "status": "modified"}], "Unknown checkout"),
    ],
)
def test_full_runs_include_beta_database(scope_module, files, reason):
    selection = scope_module.select_scope(files, reason=reason)
    assert selection["database"] == selection["beta_database"] == "true"


@pytest.mark.parametrize(
    "path",
    [
        "omnigent/server/app.py",
        "tests/factory/test_ticket_store.py",
        "omnigent/server/auth.py",
        "omnigent/server/scheduled/schedule.py",
        "omnigent/runtime/policies/engine.py",
        "web/src/App.tsx",
        "README.md",
        "deploy/docker/Dockerfile",
    ],
)
def test_unrelated_changes_skip_dialect_lanes(scope_module, path):
    selection = scope_module.select_scope([{"filename": path, "status": "modified"}])
    assert selection["database"] == selection["beta_database"] == "false"
    assert selection["backend"] == "true"


def test_added_store_file_runs_dialect_lanes(scope_module):
    selection = scope_module.select_scope(
        [{"filename": "omnigent/stores/new_store.py", "status": "A"}]
    )
    assert selection["database"] == "true"


def test_added_unrelated_file_skips_dialect_lanes(scope_module):
    selection = scope_module.select_scope(
        [{"filename": "omnigent/server/new_route.py", "status": "A"}]
    )
    assert selection["database"] == selection["beta_database"] == "false"
    assert selection["backend"] == "true"


def test_database_path_among_unrelated_changes_runs_dialect_lanes(scope_module):
    selection = scope_module.select_scope(
        [
            {"filename": "omnigent/server/app.py", "status": "modified"},
            {"filename": "omnigent/stores/host_store.py", "status": "modified"},
        ]
    )
    assert selection["database"] == "true"


@pytest.mark.parametrize(
    "path,status,runs_tooling",
    [
        ("omnigent/server/app.py", "modified", False),
        ("web/src/App.tsx", "modified", False),
        ("tests/server/test_app.py", "A", False),
        (".github/workflows/merge-ready.yml", "modified", True),
        (".github/scripts/merge-ready/required.sh", "modified", True),
        ("scripts/install_oss.sh", "modified", True),
        ("dev/lint/custom_lint.py", "modified", True),
        ("tests/scripts/test_dependency_ci.py", "modified", True),
        ("tests/conftest.py", "modified", True),
        ("uv.lock", "modified", True),
        ("deploy/docker/Dockerfile.alpine", "A", True),
        ("examples/new-extension/web/package.json", "D", True),
    ],
)
def test_ci_tooling_tests_run_only_when_tooling_can_change(
    scope_module, path, status, runs_tooling
):
    selection = scope_module.select_scope([{"filename": path, "status": status}])
    groups = [row["group"] for row in json.loads(selection["python_matrix"])["include"]]
    assert ("ci-tooling" in groups) == runs_tooling
    assert "misc" in groups


@pytest.mark.parametrize("reason", ["Push, scheduled and manual runs use full CI", ""])
def test_unscoped_runs_include_ci_tooling(scope_module, reason):
    selection = scope_module.select_scope([], reason=reason)
    assert json.loads(selection["python_matrix"])["include"] == scope_module.expand_shards(
        _pytest_matrix()
    )


def test_ci_tooling_tests_leave_the_catch_all_shard():
    groups = {
        row["group"]: row["paths"].split()
        for row in json.loads((CI / "python-matrix.json").read_text())
    }
    assert groups["ci-tooling"] == ["tests/scripts"]
    assert "--ignore=tests/scripts" in groups["misc"]


def _pytest_matrix() -> list[dict[str, Any]]:
    return json.loads((CI / "python-matrix.json").read_text())


def test_sharded_groups_expand_to_hash_partitioned_rows(scope_module):
    rows = scope_module.expand_shards([{"group": "server", "paths": "tests/server", "shards": 2}])
    assert rows == [
        {
            "group": "server",
            "paths": "tests/server",
            "shard_id": 0,
            "num_shards": 2,
            "shard_suffix": "-1of2",
        },
        {
            "group": "server",
            "paths": "tests/server",
            "shard_id": 1,
            "num_shards": 2,
            "shard_suffix": "-2of2",
        },
    ]
    step = next(
        step["run"]
        for step in yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"][
            "pytest"
        ]["steps"]
        if step.get("name") == "Run pytest"
    )
    assert "--shard-id=${{ matrix.shard_id || 0 }}" in step
    assert "--num-shards=${{ matrix.num_shards || 1 }}" in step


def _matrix_tokens(paths: str) -> tuple[list[str], list[str]]:
    roots: list[str] = []
    ignored: list[str] = []
    for token in paths.split():
        if token.startswith("--ignore="):
            ignored.append(token.removeprefix("--ignore="))
        else:
            assert not token.startswith("-"), token
            roots.append(token)
    return roots, ignored


def _is_test_file(path: Path) -> bool:
    return path.is_file() and (path.name.startswith("test_") or path.name.endswith("_test.py"))


def _covers(root: str, rel: str) -> bool:
    return rel == root or rel.startswith(root.rstrip("/") + "/")


def _collected_matrix_files(paths: str) -> set[str]:
    """Test files pytest collects from a matrix `paths` string."""
    roots, ignored = _matrix_tokens(paths)
    collected: set[str] = set()
    for root in roots:
        path = ROOT / root
        assert path.exists(), root
        candidates = [path] if path.is_file() else list(path.rglob("*.py"))
        for candidate in candidates:
            if not _is_test_file(candidate):
                continue
            rel = candidate.relative_to(ROOT).as_posix()
            if any(_covers(item, rel) for item in ignored):
                continue
            collected.add(rel)
    return collected


def test_each_test_path_belongs_to_one_pytest_group(scope_module):
    """Default shards partition test files; the databricks mark is a second pass."""
    matrix = _pytest_matrix()
    assert len({row["group"] for row in matrix}) == len(matrix)
    rows = [row for row in matrix if row.get("markexpr") != "databricks"]
    owner: dict[str, str] = {}
    for row in rows:
        for rel in _collected_matrix_files(row["paths"]):
            assert rel not in owner, f"{rel} is in {owner[rel]} and {row['group']}"
            owner[rel] = row["group"]

    for directory in ("tests/server/integration", "tests/stores"):
        files = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / directory).rglob("*.py")
            if _is_test_file(path)
        }
        missing = sorted(files - owner.keys())
        assert not missing, f"{directory} files missing from the matrix: {missing}"
        assert files == {rel for rel in owner if _covers(directory, rel)}

    for row in rows:
        _roots, ignored = _matrix_tokens(row["paths"])
        for item in ignored:
            if not (ROOT / item).is_file():
                continue
            assert owner.get(item) not in {None, row["group"]}, item

    databricks = next(row for row in matrix if row.get("markexpr") == "databricks")
    assert _collected_matrix_files(databricks["paths"]) <= owner.keys()

    by_name = {row["group"]: row for row in matrix}
    core = by_name["server-integration-core"]
    integration = by_name["server-integration"]
    assert core["workers"] == integration["workers"]
    assert core["dist"] == integration["dist"]
    assert "workers" not in by_name["stores"] and "workers" not in by_name["stores-core"]
    assert by_name["stores-core"]["dist"] == by_name["stores"]["dist"]
    for core_name, parent_name in (("server-rest-core", "server-rest"), ("misc-core", "misc")):
        assert by_name[core_name].get("workers") == by_name[parent_name].get("workers")
        assert by_name[core_name].get("dist") == by_name[parent_name].get("dist")

    selection = scope_module.select_scope(
        [{"filename": "omnigent/stores/host_store.py", "status": "modified"}]
    )
    selected = {row["group"] for row in json.loads(selection["python_matrix"])["include"]}
    assert {
        "server-integration",
        "server-integration-core",
        "stores",
        "stores-core",
        "server-rest",
        "server-rest-core",
        "misc",
        "misc-core",
    } <= selected

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert (
        workflow["jobs"]["pytest"]["strategy"]["matrix"]
        == "${{ fromJSON(needs.scope.outputs.python_matrix) }}"
    )
    assert "pytest" in workflow["jobs"]["result"]["needs"]
    required = (ROOT / ".github/scripts/merge-ready/required.sh").read_text()
    for name in ("stores", "server-rest"):
        assert f'"Pytest ({name})"' in required
        assert name in by_name


def test_gradle_wrapper_bundle_keeps_the_android_profile(scope_module):
    paths = [
        "web/android/gradlew",
        "web/android/gradlew.bat",
        "web/android/gradle/wrapper/gradle-wrapper.jar",
        "web/android/gradle/wrapper/gradle-wrapper.properties",
    ]
    selection = scope_module.select_scope(
        [{"filename": path, "status": "modified"} for path in paths]
    )
    assert selection["dependency"] == "true"
    assert selection["reason"] == "Dependency scopes: android"
    assert selection["ui"] == "none"


@pytest.mark.parametrize("changed", ["sqlalchemy", "greenlet", "typing-extensions", "unrelated"])
def test_python_lock_updates_keep_all_database_and_image_checks(scope_module, changed):
    before = """
[[package]]
name = "sqlalchemy"
version = "2.0.0"
dependencies = [{name = "greenlet"}]
[[package]]
name = "greenlet"
version = "3.0.0"
dependencies = [{name = "typing-extensions"}]
[[package]]
name = "typing-extensions"
version = "4.0.0"
[[package]]
name = "unrelated"
version = "1.0.0"
"""
    after = before.replace(f'name = "{changed}"\nversion = "', f'name = "{changed}"\nversion = "9')
    selection = scope_module.select_scope(
        [{"filename": "uv.lock", "status": "modified"}], read=lambda _: (before, after)
    )
    assert selection["database"] == "true"
    assert selection["docker"] == "true"
    assert selection["e2e"] == "true"


def test_python_manifest_changes_retain_database_and_image_checks(scope_module):
    selection = scope_module.select_scope(
        [{"filename": "pyproject.toml", "status": "modified"}],
        read=lambda _: (
            '[project]\ndependencies=["demo>=1"]',
            '[project]\ndependencies=["demo>=2"]',
        ),
    )
    assert selection["dependency"] == selection["database"] == selection["docker"] == "true"


@pytest.mark.parametrize("section", ["catalog", "catalogs", "overrides", "settings"])
def test_workspace_versions_are_distinct_from_configuration(scope_module, section):
    before = f"packages:\n  - web\n{section}:\n  pkg: 1.0.0\n"
    after = before.replace("1.0.0", "1.0.1")
    selection = scope_module.select_scope(
        [{"filename": "pnpm-workspace.yaml", "status": "modified"}],
        read=lambda _: (before, after),
    )
    assert selection["dependency"] == str(section != "settings").lower()


def test_pr_docker_build_restores_cache_without_saving():
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker-build.yml").read_text())
    build_steps = {
        step["name"]: step
        for step in workflow["jobs"]["build"]["steps"]
        if str(step.get("uses", "")).startswith("docker/build-push-action@")
    }
    server = build_steps["Build server image (amd64, no push)"]
    ubi = build_steps["Build UBI server image"]
    assert server["with"]["cache-from"] == "type=gha"
    assert "cache-to" not in server["with"]
    # Publish writes only the default GHA scope, so a UBI restore has no producer.
    assert "cache-from" not in ubi["with"]
    assert "cache-to" not in ubi["with"]


def test_configured_container_manifests_have_consumer_coverage(scope_module):
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
    update = next(row for row in config["updates"] if row["package-ecosystem"] == "docker")
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker-build.yml").read_text())
    triggers = workflow[True]["pull_request"]["paths"]
    for directory in update["directories"]:
        for path in (ROOT / directory.lstrip("/")).glob("Dockerfile*"):
            if path.suffix == ".dockerignore":
                continue
            name = path.relative_to(ROOT).as_posix()
            assert (
                scope_module.file_scope(name, read=lambda _: ("FROM demo:1", "FROM demo:2"))
                == "docker"
            )
            assert name in triggers or f"{path.parent.relative_to(ROOT)}/**" in triggers
            assert (
                name in (ROOT / ".github/workflows/docker-build.yml").read_text()
                or "cloudflare" in name
            )


def test_bug_burndown_fixture_runs_web_contract_on_pr_and_push(scope_module):
    path = "tests/spaces/bug_burndown_guard_rules.json"
    workflow = yaml.safe_load((ROOT / ".github/workflows/web-tests.yml").read_text())
    for event in ("pull_request", "push"):
        assert path in workflow[True][event]["paths"]
    selection = scope_module.select_scope([{"filename": path, "status": "modified"}])
    assert selection["web"] == "true"


def test_cross_ecosystem_bundle_retains_each_consumer(scope_module):
    changes = {
        path: values
        for _scope, files in ECOSYSTEM_CHANGES.values()
        for path, values in files.items()
    }
    selection = scope_module.select_scope(
        [{"filename": path, "status": "modified"} for path in changes], read=changes.__getitem__
    )
    assert selection["dependency"] == "true"
    assert all(
        selection[key] == "true"
        for key in (
            "backend",
            "e2e",
            "integration",
            "windows",
            "ios",
            "web",
            "docker",
            "omnidev",
            "sidecar",
        )
    )
    assert selection["ui"] == "full"


@pytest.fixture
def merged_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", "/dev/null")
    for name in (OMNIDEV, SIDECAR, HOOKS, "pnpm-lock.yaml", "web/package.json", "uv.lock"):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            ' {"dependencies": {"pkg": "^1.0.0"}}\n'
            if name.endswith("package.json")
            else "repos:\n  - rev: v1.0.0\n"
            if name == HOOKS
            else 'version = 1\n[[package]]\nname = "demo"\nversion = "1.0.0"\n'
            if name == "uv.lock"
            else "before\n"
        )
    git("add", ".")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "dependency")
    return repo, git


def run_selection(tmp_path, repo, head, merge, *, event_name="pull_request"):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": head}}}))
    output = tmp_path / "output"
    process = subprocess.run(
        [sys.executable, str(CI / "dependency_scope.py")],
        cwd=repo,
        env=dict(
            os.environ,
            GITHUB_EVENT_NAME=event_name,
            GITHUB_EVENT_PATH=str(event),
            GITHUB_SHA=merge,
            GITHUB_OUTPUT=str(output),
            GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 0, process.stderr
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


@pytest.mark.parametrize(
    ("paths", "backend", "e2e", "omnidev", "sidecar", "ui"),
    [
        ([OMNIDEV], False, False, True, False, "none"),
        ([SIDECAR], False, False, False, True, "sidecar"),
        ([OMNIDEV, SIDECAR], False, False, True, True, "sidecar"),
        ([HOOKS], False, False, False, False, "none"),
        (["pnpm-lock.yaml"], False, True, False, False, "full"),
        (["pnpm-lock.yaml", "web/package.json"], False, True, False, False, "full"),
        ([OMNIDEV, "pnpm-lock.yaml"], False, True, True, False, "full"),
        ([SIDECAR, HOOKS], False, False, False, True, "sidecar"),
        ([SIDECAR, "uv.lock"], True, True, False, True, "full"),
        (["omnigent/runner/app.py"], True, True, True, True, "full"),
        (
            [".github/actions/setup-harness-cli/locks/codex/package-lock.json"],
            True,
            True,
            True,
            True,
            "full",
        ),
        ([".github/workflows/ci.yml"], True, True, True, True, "full"),
    ],
)
def test_merge_diff_selects_union_and_drives_existing_matrices(
    tmp_path, merged_repo, paths, backend, e2e, omnidev, sidecar, ui
):
    repo, git = merged_repo
    for name in paths:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            ' {"dependencies": {"pkg": "^1.0.1"}}\n'
            if name.endswith("package.json")
            else "repos:\n  - rev: v1.0.1\n"
            if name == HOOKS
            else 'version = 1\n[[package]]\nname = "demo"\nversion = "1.0.1"\n'
            if name == "uv.lock"
            else "after\n"
        )
    git("add", ".")
    git("commit", "-qm", "update")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("merge", "--no-ff", "-qm", "merge", "dependency")
    merge = git("rev-parse", "HEAD")
    # Match actions/checkout's shallow merge checkout; diff needs only its parents.
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", "--depth=2", repo.as_uri(), str(checkout)], check=True)
    scope = run_selection(tmp_path, checkout, head, merge)
    assert {key: scope[key] for key in ("backend", "e2e", "omnidev", "sidecar", "ui")} == {
        "backend": str(backend).lower(),
        "e2e": str(e2e).lower(),
        "omnidev": str(omnidev).lower(),
        "sidecar": str(sidecar).lower(),
        "ui": ui,
    }
    for script, selected in (
        ("e2e-shard-matrix.sh", e2e),
        ("integration-matrix.sh", backend),
    ):
        output = tmp_path / script
        subprocess.run(
            ["bash", str(CI / script)],
            env=dict(
                os.environ,
                GITHUB_OUTPUT=str(output),
                EVENT_NAME="pull_request",
                RUN_TESTS=str(selected).lower(),
                NUM_SHARDS="4",
            ),
            check=True,
        )
        matrix = json.loads(output.read_text().split("=", 1)[1])
        assert bool(matrix["include"]) == selected


@pytest.mark.parametrize("script", ["integration-matrix.sh", "e2e-shard-matrix.sh"])
@pytest.mark.parametrize(
    ("event", "draft", "run_tests", "selected"),
    [
        ("pull_request", "false", "false", False),
        ("pull_request", "true", "true", False),
        ("pull_request", "false", "true", True),
        ("schedule", "", "true", True),
        ("workflow_dispatch", "", "true", True),
    ],
)
def test_matrix_skip_output_matches_job_guard(tmp_path, script, event, draft, run_tests, selected):
    output = tmp_path / "output"
    subprocess.run(
        ["bash", str(CI / script)],
        env=dict(
            os.environ,
            GITHUB_OUTPUT=str(output),
            EVENT_NAME=event,
            IS_DRAFT=draft,
            RUN_TESTS=run_tests,
            NUM_SHARDS="4",
        ),
        check=True,
    )
    matrix = output.read_text().strip().removeprefix("matrix=")
    assert (matrix != '{"include":[]}') == selected
    assert bool(json.loads(matrix)["include"]) == selected


@pytest.mark.parametrize(
    ("dependency", "ui_scope", "rendered"),
    [
        ("true", "full", True),
        ("true", "none", False),
        ("true", "sidecar", False),
        ("false", "full", True),
    ],
)
def test_ui_snapshot_detect_renders_web_dependency_bumps(tmp_path, dependency, ui_scope, rendered):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ui-snapshot.yml").read_text())
    step = next(s for s in workflow["jobs"]["detect"]["steps"] if s.get("id") == "changes")
    fake_gh = tmp_path / "bin" / "gh"
    fake_gh.parent.mkdir()
    fake_gh.write_text("#!/bin/sh\nprintf 'pnpm-lock.yaml\\nweb/package.json\\n'\n")
    fake_gh.chmod(0o755)
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-c", step["run"]],
        env=dict(
            os.environ,
            PATH=f"{fake_gh.parent}{os.pathsep}{os.environ['PATH']}",
            GITHUB_OUTPUT=str(output),
            DEPENDENCY=dependency,
            UI_SCOPE=ui_scope,
            PR="1",
            REPO="omnigent-ai/omnigent",
        ),
        check=True,
    )
    assert output.read_text().strip() == f"ui={str(rendered).lower()}"


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_head",
        "wrong_merge",
        "no_merge",
        "deleted",
        "renamed",
        "empty",
        "push",
        "schedule",
        "workflow_dispatch",
    ],
)
def test_unknown_or_non_pr_input_keeps_full_coverage(tmp_path, merged_repo, fault):
    repo, git = merged_repo
    if fault == "deleted":
        (repo / SIDECAR).unlink()
    elif fault == "renamed":
        git("mv", SIDECAR, "tests/codex_parity/sidecar/renamed.lock")
    elif fault != "empty":
        (repo / SIDECAR).write_text("after\n")
    git("add", ".")
    git("commit", "--allow-empty", "-qm", "update")
    head = git("rev-parse", "HEAD")
    if fault != "no_merge":
        git("checkout", "-q", "main")
        git("merge", "--no-ff", "-qm", "merge", "dependency")
    merge = git("rev-parse", "HEAD")
    scope = run_selection(
        tmp_path,
        repo,
        "a" * 40 if fault == "wrong_head" else head,
        "b" * 40 if fault == "wrong_merge" else merge,
        event_name=fault if fault in {"push", "schedule", "workflow_dispatch"} else "pull_request",
    )
    assert scope["backend"] == scope["e2e"] == scope["omnidev"] == scope["sidecar"] == "true"
    assert scope["ui"] == "full"
    assert (
        scope["database"]
        == scope["beta_database"]
        == str(fault not in {"deleted", "renamed"}).lower()
    )
    if fault in {"push", "schedule", "workflow_dispatch"}:
        assert scope["reason"] == "Push, scheduled and manual runs use full CI"


def test_cockroachdb_lane_runs_schema_ddl_in_its_own_entry():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    entries = jobs["stores-cockroachdb"]["strategy"]["matrix"]["include"]
    lanes = {
        (entry["crdb_version"], entry.get("suffix", "")): entry.get("markexpr", "not databricks")
        for entry in entries
    }
    assert lanes == {
        ("23.2.28", ""): "not databricks",
        ("25.2.10", ""): "not databricks and not crdb_schema_ddl",
        ("25.2.10", "-ddl"): "not databricks and crdb_schema_ddl",
    }


def test_workflows_connect_selection_to_jobs():
    workflows = {
        name: yaml.safe_load((ROOT / ".github/workflows" / f"{name}.yml").read_text())
        for name in ("ci", "e2e", "e2e-ui", "integration", "web-tests", "docker-build", "windows")
    }
    for name, workflow in workflows.items():
        setup = workflow["jobs"]["setup" if name in {"e2e", "e2e-ui", "integration"} else "scope"]
        checkout = next(step for step in setup["steps"] if "checkout@" in step.get("uses", ""))
        assert checkout["with"]["fetch-depth"] == 2
        assert setup["needs"] == "gate"
        assert any(
            step.get("uses") == "./.github/actions/dependency-ci-scope" for step in setup["steps"]
        )
    for name in ("integration", "e2e", "e2e-ui"):
        job = workflows[name]["jobs"][name]
        # Job conditions run before GitHub expands (and rejects) an empty matrix.
        assert job.get("if") == "needs.setup.outputs.matrix != '{\"include\":[]}'"
        assert job["strategy"]["matrix"] == "${{ fromJSON(needs.setup.outputs.matrix) }}"
    for name in ("stores-postgres", "stores-mysql"):
        commands = [
            step["run"]
            for step in workflows["ci"]["jobs"][name]["steps"]
            if "pytest" in step.get("run", "")
        ]
        assert len(commands) == 1
        for path in ("tests/factory/test_beta_*.py", "tests/factory/test_mysql_index_hints.py"):
            assert path in commands[0].split(), (name, path)
    assert workflows["ci"]["jobs"]["scope"]["name"] == "CI coverage scope"
    assert workflows["e2e"]["jobs"]["setup"]["name"] == "E2E coverage scope"
    assert workflows["e2e-ui"]["jobs"]["setup"]["name"] == "UI coverage scope"
    assert workflows["web-tests"]["jobs"]["scope"]["name"] == "Web coverage scope"
    web_steps = workflows["web-tests"]["jobs"]["web-test"]["steps"]
    checkouts = [step for step in web_steps if "checkout@" in step.get("uses", "")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["fetch-depth"] == 2
    peer_check = next(
        step for step in web_steps if step.get("name") == "Validate changed dependency peers"
    )
    assert peer_check["if"] == "github.event_name == 'pull_request'"
    assert "check_npm_peers.py --base HEAD^1" in peer_check["run"]
    peer_setup = next(
        step
        for step in web_steps
        if step.get("name") == "Set up uv for dependency peer validation"
    )
    assert peer_setup["if"] == peer_check["if"]
    # Full CI must retain the consumers checked for dependency-only changes.
    for name in ("Install other workspace dependencies", "Test and build workspace consumers"):
        step = next(step for step in web_steps if step.get("name") == name)
        assert "if" not in step
    assert workflows["web-tests"]["jobs"]["web-test"]["name"] == "web test"
    vitest = workflows["web-tests"]["jobs"]["web-vitest"]
    assert vitest["needs"] == "scope"
    assert vitest["if"] == (
        "${{ !github.event.pull_request.draft && needs.scope.outputs.web == 'true' }}"
    )
    coverage = next(
        step for step in vitest["steps"] if step.get("name") == "Run tests with coverage"
    )
    assert coverage["if"] == "github.event_name == 'push'"
    assert coverage["run"] == (
        "pnpm --filter web exec vitest run "
        "--shard=${{ matrix.shard }}/${{ strategy.job-total }} "
        "--coverage --reporter=blob "
        "--outputFile=vitest-reports/blob-${{ matrix.shard }}.json"
    )
    blob_upload = next(
        step for step in vitest["steps"] if step.get("name") == "Upload coverage blob"
    )
    assert blob_upload["if"] == "always() && github.event_name == 'push'"
    assert blob_upload["with"]["name"] == (
        "ui-coverage-blob-${{ github.run_id }}-${{ matrix.shard }}"
    )
    assert blob_upload["with"]["path"] == "web/vitest-reports/"
    merge = workflows["web-tests"]["jobs"]["web-coverage"]
    assert merge["needs"] == ["scope", "web-vitest"]
    assert merge["if"] == (
        "${{ always() && github.event_name == 'push' && needs.scope.outputs.web == 'true' }}"
    )
    merge_steps = merge["steps"]
    download = next(step for step in merge_steps if step.get("name") == "Download coverage blobs")
    assert download["with"]["pattern"] == "ui-coverage-blob-${{ github.run_id }}-*"
    assert download["with"]["path"] == blob_upload["with"]["path"]
    assert download["with"]["merge-multiple"] is True
    blob_guard = next(step for step in merge_steps if step.get("id") == "coverage-blobs")
    assert "if" not in blob_guard
    assert "-ne 8" in blob_guard["run"]
    merge_run = next(step for step in merge_steps if step.get("name") == "Merge coverage reports")
    assert "if" not in merge_run
    assert merge_run["run"] == (
        "pnpm --filter web exec vitest --merge-reports=vitest-reports --coverage"
    )
    assert (
        merge_steps.index(download) < merge_steps.index(blob_guard) < merge_steps.index(merge_run)
    )
    for name in ("Summarize coverage", "Upload UI coverage summary"):
        step = next(step for step in merge_steps if step.get("name") == name)
        assert step["if"] == (
            "always() && github.event_name == 'push' && steps.coverage-blobs.outcome == 'success'"
        )
        assert merge_steps.index(merge_run) < merge_steps.index(step)
    assert "web-coverage" in workflows["web-tests"]["jobs"]["result"]["needs"]
    assert vitest["strategy"]["fail-fast"] is False
    assert vitest["strategy"]["matrix"]["shard"] == [1, 2, 3, 4, 5, 6, 7, 8]
    vitest_step = next(step for step in vitest["steps"] if step.get("name") == "Run tests")
    assert vitest_step["if"] == "github.event_name == 'pull_request'"
    vitest_run = vitest_step["run"]
    # pnpm's `--` is forwarded to Vitest and disables --shard. exec must pass it.
    assert vitest_run == (
        "pnpm --filter web exec vitest run --shard=${{ matrix.shard }}/${{ strategy.job-total }}"
    )
    e2e_steps = workflows["e2e"]["jobs"]["e2e"]["steps"]
    e2e_run = next(step for step in e2e_steps if step.get("uses") == "./.github/actions/e2e-run")
    action = yaml.safe_load((ROOT / ".github/actions/e2e-run/action.yml").read_text())
    assert (
        e2e_run["with"].get("dependency_smoke", action["inputs"]["dependency_smoke"]["default"])
        == "false"
    )
    matrix = next(
        step for step in workflows["e2e"]["jobs"]["setup"]["steps"] if step.get("id") == "matrix"
    )
    assert matrix["env"]["NUM_SHARDS"] == "16"
    jobs = workflows["ci"]["jobs"]
    sidecar_cache = next(
        step for step in jobs["codex-parity"]["steps"] if step.get("id") == "sidecar-cache"
    )
    assert sidecar_cache["with"]["path"] == ".tmp-codex-parity-target"
    for job, manifest in (
        ("omnidev", "dev/omnidev/Cargo.toml"),
        ("codex-parity", "tests/codex_parity/sidecar/Cargo.toml"),
    ):
        rust_test = next(
            step for step in jobs[job]["steps"] if "cargo test --locked" in step.get("run", "")
        )
        assert manifest in rust_test["run"]
        assert "if" not in rust_test
    python_install = next(
        step for step in jobs["pytest"]["steps"] if step.get("name") == "Install dependencies"
    )
    assert "--extra openshell --extra kubernetes" in python_install["run"]
    sdk_check = next(
        step
        for step in jobs["pytest"]["steps"]
        if step.get("name") == "Check installed sandbox SDK consumers"
    )
    assert sdk_check["if"] == "matrix.group == 'server-rest'"
    assert "kubernetes._ensure_sdk()" in sdk_check["run"]
    assert "openshell._ensure_sdk()" in sdk_check["run"]
    claude_job = jobs["claude-containment"]
    assert claude_job["needs"] == "scope"
    assert "needs.scope.outputs.backend == 'true'" in claude_job["if"]
    cli_test = next(
        step
        for step in claude_job["steps"]
        if step.get("name") == "Test real CLI skill and child execution paths"
    )
    assert cli_test["env"]["OMNIGENT_CLAUDE_CLI_E2E"] == "1"
    assert "--reruns 0" in cli_test["run"]
    assert "test_real_cli_bash_tool_round_trip_and_inline_skill_finish" in cli_test["run"]
    assert "test_sdk_real_cli_bash_policy_runs_before_execution" in cli_test["run"]
    assert "test_each_cli_execution_path_inherits_the_sandbox" in cli_test["run"]
    assert "test_bound_host_proc_does_not_expose_synthetic_parent" in cli_test["run"]
    assert "test_session_terminal_runs_real_cli_with_automatic_model_access" in cli_test["run"]
    assert "test_omnigent_run_cli_with_contained_claude" in cli_test["run"]
    assert "os-shell-roundtrip or terminal-roundtrip" in cli_test["run"]
    bubblewrap_step = next(
        step for step in claude_job["steps"] if step.get("name") == "Enable Bubblewrap"
    )
    assert "bubblewrap ripgrep tmux" in bubblewrap_step["run"]
    assert "net.ipv4.ip_unprivileged_port_start=0" in bubblewrap_step["run"]
    assert "len(cases) != 23 or skipped" in cli_test["run"]
    seatbelt_job = jobs["seatbelt-containment"]
    assert seatbelt_job["needs"] == "scope"
    assert seatbelt_job["runs-on"] == "macos-15"
    assert "needs.scope.outputs.backend == 'true'" in seatbelt_job["if"]
    assert any(
        step.get("uses", "").startswith("actions/setup-node@")
        and step["with"]["node-version"] == "22"
        for step in seatbelt_job["steps"]
    )
    seatbelt_test = next(
        step
        for step in seatbelt_job["steps"]
        if step.get("name") == "Test Seatbelt containment and standalone shell ownership"
    )
    assert seatbelt_test["env"]["OMNIGENT_CLAUDE_CLI_E2E"] == "1"
    assert "--reruns 0" in seatbelt_test["run"]
    assert "test_sibling_cannot_read_process_arguments" in seatbelt_test["run"]
    assert "test_seatbelt_denies_new_hardlink_from_readonly_source" in seatbelt_test["run"]
    assert "test_real_callback_cannot_read_parent_keychain" in seatbelt_test["run"]
    assert "test_real_cli_bash_tool_round_trip_and_inline_skill_finish" in seatbelt_test["run"]
    assert "test_real_cli_hook_cannot_retrieve_login_keychain_canary" in seatbelt_test["run"]
    assert any(step.get("with", {}).get("harness") == "claude" for step in seatbelt_job["steps"])
    assert "test_standalone_shell_dispatch.py" in seatbelt_test["run"]
    assert (
        "test_real_claude_sdk_requests_have_private_relays_and_parent_owned_credentials[darwin-seatbelt]"
        in seatbelt_test["run"]
    )
    assert (
        "test_high_numbered_control_sockets_support_both_startup_directions"
        in seatbelt_test["run"]
    )
    assert "len(cases) != 40 or skipped" in seatbelt_test["run"]
    assert "-k 'not linux-bwrap'" in seatbelt_test["run"]
    assert (
        "test_real_runner_shell_bounds_output_and_preserves_invalid_byte_timeouts"
        in seatbelt_test["run"]
    )
    for name in ("pytest", "stores-postgres", "stores-cockroachdb", "stores-mysql"):
        assert jobs[name]["needs"] == "scope"
        output = "backend" if name == "pytest" else "database"
        assert f"needs.scope.outputs.{output} == 'true'" in jobs[name]["if"]
    action = yaml.safe_load((ROOT / ".github/actions/dependency-ci-scope/action.yml").read_text())
    assert (
        action["outputs"]["beta_database"]["value"] == "${{ steps.scope.outputs.beta_database }}"
    )
    assert jobs["scope"]["outputs"]["beta_database"] == "${{ steps.scope.outputs.beta_database }}"
    for name in ("stores-postgres", "stores-mysql"):
        assert jobs[name]["if"] == (
            "${{ !github.event.pull_request.draft && "
            "(needs.scope.outputs.database == 'true' || "
            "needs.scope.outputs.beta_database == 'true') }}"
        )
    assert jobs["stores-cockroachdb"]["if"] == (
        "${{ !github.event.pull_request.draft && needs.scope.outputs.database == 'true' }}"
    )
    for name, output in (("omnidev", "omnidev"), ("codex-parity", "sidecar")):
        assert f"needs.scope.outputs.{output} == 'true'" in jobs[name]["if"]
    for name, output in (("e2e", "e2e"), ("integration", "integration")):
        matrix = next(
            step
            for step in workflows[name]["jobs"]["setup"]["steps"]
            if step.get("id") == "matrix"
        )
        assert matrix["env"]["RUN_TESTS"] == "${{ steps.scope.outputs." + output + " }}"
    ui = workflows["e2e-ui"]["jobs"]
    shard = next(step for step in ui["setup"]["steps"] if step.get("id") == "matrix")
    assert "steps.scope.outputs.ui != 'full'" in shard["env"]["NUM_SHARDS"]
    assert "needs.setup.outputs.ui == 'full'" in ui["browser-contract"]["if"]
    run = next(step for step in ui["e2e-ui"]["steps"] if step.get("name") == "Run UI e2e tests")
    assert run["env"]["UI_SCOPE"] == "${{ needs.setup.outputs.ui }}"
    assert "--ui-codex-sidecar-only" in run["run"]
    for workflow, selection, result_name, suite in (
        (workflows["ci"], "scope", "CI result", "ci"),
        (workflows["e2e-ui"], "setup", "E2E UI result", "ui"),
        (workflows["web-tests"], "scope", "Web result", "web"),
        (workflows["docker-build"], "scope", "Docker result", "docker"),
    ):
        result = workflow["jobs"]["result"]
        assert result["name"] == result_name
        assert result["if"] == "always()"
        test_jobs = set(workflow["jobs"]) - {"gate", selection, "result", "coverage-report"}
        assert set(result["needs"]) == test_jobs | {selection}
        # Reject a failed security/selection prerequisite before checking out PR code.
        guard = result["steps"][0]
        assert guard["env"]["SELECTION_RESULT"] == "${{ needs." + selection + ".result }}"
        for status in ("success", "failure", "skipped", "cancelled"):
            process = subprocess.run(
                ["bash", "-e", "-c", guard["run"]],
                env=dict(os.environ, SELECTION_RESULT=status),
                check=False,
            )
            assert (process.returncode == 0) == (status == "success")
        assert "checkout@" in result["steps"][1]["uses"]
        validate = next(
            step
            for step in result["steps"]
            if step.get("name") == "Require selected consumer results"
        )
        assert validate["env"]["NEEDS"] == "${{ toJSON(needs) }}"
        assert validate["run"] == f"python3 .github/scripts/ci/require_results.py {suite}"
        if suite == "web":
            assert validate["env"]["EVENT_NAME"] == "${{ github.event_name }}"


@pytest.mark.parametrize("blob_count", [0, 7, 8, 9])
def test_web_coverage_requires_all_blobs(tmp_path: Path, blob_count: int):
    workflow = yaml.safe_load((ROOT / ".github/workflows/web-tests.yml").read_text())
    guard = next(
        step
        for step in workflow["jobs"]["web-coverage"]["steps"]
        if step.get("id") == "coverage-blobs"
    )
    blobs = tmp_path / "web/vitest-reports"
    blobs.mkdir(parents=True)
    for shard in range(1, blob_count + 1):
        (blobs / f"blob-{shard}.json").write_text("{}")
    process = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", guard["run"]],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (process.returncode == 0) == (blob_count == 8)
    if blob_count != 8:
        assert f"Expected 8 coverage blobs, found {blob_count}" in process.stdout


def _run_merge_gate(
    tmp_path: Path,
    snapshots: list[dict[str, Any]],
    now: str = "2026-10-19T12:00:00Z",
) -> subprocess.CompletedProcess[str]:
    """Run evaluate-checks.sh against a fake ``gh`` serving API snapshots.

    Each read of the check runs advances to the next snapshot (the last one
    repeats), so a test can model checks that GitHub updates between reads.
    The fake date fixes the policy clock without a production override.
    """
    fixtures = tmp_path / "api.json"
    fixtures.write_text(json.dumps(snapshots))
    gh = tmp_path / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "snapshots = json.loads(Path(os.environ['TEST_GATE_API']).read_text())\n"
        "reads = Path(os.environ['TEST_GATE_API'] + '.reads')\n"
        "count = int(reads.read_text()) if reads.exists() else 0\n"
        "if '/check-runs' in sys.argv[2]:\n"
        "    count += 1\n"
        "    reads.write_text(str(count))\n"
        "api = snapshots[min(max(count, 1), len(snapshots)) - 1]\n"
        "endpoint = 'checks' if '/check-runs' in sys.argv[2] else 'runs'\n"
        "if api.get('api_error') == endpoint:\n"
        "    sys.exit(1)\n"
        "response = api[endpoint]\n"
        "subprocess.run(['jq', '-r', sys.argv[sys.argv.index('--jq')+1]], "
        "input=json.dumps(response), text=True, check=True)\n"
    )
    gh.chmod(0o755)
    date = tmp_path / "date"
    date.write_text(
        f"#!/bin/sh\nprintf '%s\\n' '{int(datetime.fromisoformat(now).timestamp())}'\n"
    )
    date.chmod(0o755)
    return subprocess.run(
        ["bash", str(ROOT / ".github/scripts/merge-ready/evaluate-checks.sh")],
        env=dict(
            os.environ,
            PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            TEST_GATE_API=str(fixtures),
            REPO="example/project",
            SHA="a" * 40,
            GITHUB_OUTPUT=str(tmp_path / "gate-output"),
            MERGE_READY_LAG_DELAY_S="0",
        ),
        text=True,
        capture_output=True,
        timeout=120,
    )


def _check_reads(tmp_path: Path) -> int:
    return int((tmp_path / "api.json.reads").read_text())


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "omnidev",
        "parity",
        "ui",
        "scope",
        "queued",
        "cancelled",
        "setup",
        "skipped_result",
        "missing_result",
        "old_workflows",
        "legacy_missing_result",
        "legacy_missing_ui_result",
        "queued_retry",
        "missing_web_result",
        "failed_web_result",
        "missing_docker_result",
        "skipped_docker_result",
        "android",
    ],
)
def test_merge_gate_waits_for_selected_rust_checks(tmp_path, fault):
    checks = {
        "DCO": ("completed", "success"),
        "Pre-commit checks": ("completed", "success"),
        "CI coverage scope": ("completed", "success"),
        "CI result": ("completed", "success"),
        "UI coverage scope": ("completed", "success"),
        "E2E UI result": ("completed", "success"),
        "Web coverage scope": ("completed", "success"),
        "Web result": ("completed", "success"),
        "Docker scope": ("completed", "success"),
        "Docker result": ("completed", "success"),
        "Build unsigned AAB": ("completed", "success"),
        "Rust tests (omnidev)": ("completed", "success"),
        "Pytest (codex-parity)": ("completed", "success"),
        "E2E UI Tests (shard 0/2)": ("completed", "success"),
        "E2E UI Tests (shard 1/2)": ("completed", "success"),
    }
    if fault in {"omnidev", "parity", "ui", "scope", "android"}:
        name = {
            "omnidev": "Rust tests (omnidev)",
            "parity": "Pytest (codex-parity)",
            "ui": "E2E UI Tests (shard 1/2)",
            "scope": "CI coverage scope",
            "android": "Build unsigned AAB",
        }[fault]
        checks[name] = ("completed", "failure")
    run_status, conclusion = "completed", "success"
    if fault == "queued":
        del checks["Pytest (codex-parity)"]
        run_status, conclusion = "in_progress", "null"
    elif fault in {"cancelled", "setup"}:
        conclusion = "cancelled" if fault == "cancelled" else "failure"
    elif fault == "skipped_result":
        checks["CI result"] = ("completed", "skipped")
    elif fault == "missing_result":
        del checks["E2E UI result"]
    elif fault == "missing_web_result":
        del checks["Web result"]
    elif fault == "failed_web_result":
        checks["Web result"] = ("completed", "failure")
    elif fault == "missing_docker_result":
        del checks["Docker result"]
    elif fault == "skipped_docker_result":
        checks["Docker result"] = ("completed", "skipped")
    elif fault.startswith("legacy_missing_"):
        checks["CI scope"] = checks.pop("CI coverage scope")
        checks["UI scope"] = checks.pop("UI coverage scope")
        del checks["E2E UI result" if fault == "legacy_missing_ui_result" else "CI result"]
    elif fault == "old_workflows":
        for name in (
            "CI coverage scope",
            "CI result",
            "UI coverage scope",
            "E2E UI result",
            "Rust tests (omnidev)",
        ):
            del checks[name]
    workflows = {
        name: index
        for index, name in enumerate(
            (
                "CI",
                "E2E Tests",
                "E2E UI Tests",
                "Integration Tests",
                "Lint",
                "web Tests",
                "Docker build",
                "Android Bundle",
            ),
            start=1,
        )
    }
    check_workflows = {
        "Pre-commit checks": "Lint",
        "UI coverage scope": "E2E UI Tests",
        "UI scope": "E2E UI Tests",
        "E2E UI result": "E2E UI Tests",
        "E2E UI Tests (shard 0/2)": "E2E UI Tests",
        "E2E UI Tests (shard 1/2)": "E2E UI Tests",
        "Web coverage scope": "web Tests",
        "Web result": "web Tests",
        "Docker scope": "Docker build",
        "Docker result": "Docker build",
        "Build unsigned AAB": "Android Bundle",
    }
    api = {
        "checks": {
            "check_runs": [
                {
                    "id": index,
                    "name": name,
                    "status": status,
                    "conclusion": result,
                    "completed_at": "2026-10-19T10:00:00Z",
                    "check_suite": {"id": workflows[check_workflows.get(name, "CI")]},
                }
                for index, (name, (status, result)) in enumerate(checks.items(), start=1)
            ]
        },
        "runs": {
            "workflow_runs": [
                {
                    "name": name,
                    "status": run_status,
                    "conclusion": conclusion,
                    "created_at": "2026-10-19T10:00:00Z",
                    "check_suite_id": suite_id,
                }
                for name, suite_id in workflows.items()
            ]
        },
    }
    if fault == "queued_retry":
        api["checks"]["check_runs"].append(
            {
                "id": 100,
                "name": "Pytest (codex-parity)",
                "status": "queued",
                "conclusion": None,
                "started_at": None,
                "completed_at": None,
            }
        )
    process = _run_merge_gate(tmp_path, [api])
    assert (process.returncode == 0) == (fault in {"none", "old_workflows"}), (
        process.stdout + process.stderr
    )


_E2E_SHARDS = [
    f"E2E Tests (shard {index}/{count})" for count in (2, 4, 8) for index in range(count)
]


def _gate_snapshot(
    shard_status: str,
    e2e_runs: tuple[tuple[str, str], ...] = (("completed", "2026-10-19T10:00:00Z"),),
    failed: str | None = None,
) -> dict[str, Any]:
    """One API snapshot in which only ``E2E Tests (shard 7/8)`` may be unfinished.

    :param shard_status: Status of that shard's check run.
    :param e2e_runs: ``(status, created_at)`` for each E2E Tests workflow run.
    :param failed: A required check to report as completed with a failure.
    """
    checks = dict.fromkeys(["DCO", "Pre-commit checks", *_E2E_SHARDS], "completed")
    checks["E2E Tests (shard 7/8)"] = shard_status
    runs = [
        {
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-10-19T10:00:00Z",
            "check_suite_id": suite_id,
        }
        for suite_id, name in enumerate(("Lint", "CI", "E2E UI Tests", "Integration Tests"), 1)
    ] + [
        {
            "name": "E2E Tests",
            "status": status,
            "conclusion": "success" if status == "completed" else None,
            "created_at": created_at,
            "check_suite_id": 100 + index,
        }
        for index, (status, created_at) in enumerate(e2e_runs, 1)
    ]
    return {
        "checks": {
            "check_runs": [
                {
                    "id": index,
                    "name": name,
                    "status": status,
                    "conclusion": (
                        ("failure" if name == failed else "success")
                        if status == "completed"
                        else None
                    ),
                    "check_suite": {
                        "id": 1 if name == "Pre-commit checks" else 100 + len(e2e_runs)
                    },
                }
                for index, (name, status) in enumerate(checks.items(), start=1)
            ]
        },
        "runs": {"workflow_runs": runs},
    }


@pytest.mark.parametrize(
    ("status", "conclusion", "green"),
    [
        ("completed", "success", True),
        ("completed", "failure", False),
        ("completed", "cancelled", False),
        ("in_progress", None, False),
    ],
)
def test_merge_gate_requires_successful_workflow_for_empty_integration(
    tmp_path, status, conclusion, green
):
    snapshot = _gate_snapshot("completed")
    snapshot["checks"]["check_runs"].append(
        {
            "id": 100,
            "name": "Integration (${{ matrix.name }})",
            "status": "completed",
            "conclusion": "skipped",
        }
    )
    run = next(
        run for run in snapshot["runs"]["workflow_runs"] if run["name"] == "Integration Tests"
    )
    run.update(status=status, conclusion=conclusion)
    process = _run_merge_gate(tmp_path, [snapshot])
    assert (process.returncode == 0) == green, process.stdout + process.stderr


def test_merge_gate_rereads_a_check_that_lags_its_completed_workflow(tmp_path):
    """A completed workflow's check that still reads as running is re-read, not failed."""
    lagging = _gate_snapshot("in_progress")
    settled = _gate_snapshot("completed")
    process = _run_merge_gate(tmp_path, [lagging, lagging, settled])
    assert process.returncode == 0, process.stdout + process.stderr
    assert _check_reads(tmp_path) == 3
    assert "All required checks green" in process.stdout


@pytest.mark.parametrize("shard_id", range(8))
def test_merge_gate_blocks_each_failed_eight_shard_check(tmp_path, shard_id):
    name = f"E2E Tests (shard {shard_id}/8)"
    process = _run_merge_gate(tmp_path, [_gate_snapshot("completed", failed=name)])
    assert process.returncode == 1, process.stdout + process.stderr
    assert name in (tmp_path / "gate-output").read_text()


def test_merge_gate_reports_red_after_the_lag_rereads_run_out(tmp_path):
    process = _run_merge_gate(tmp_path, [_gate_snapshot("in_progress")])
    assert process.returncode == 1, process.stdout + process.stderr
    assert _check_reads(tmp_path) == 6
    assert "E2E Tests (shard 7/8)" in (tmp_path / "gate-output").read_text()


@pytest.mark.parametrize(
    "snapshot",
    [
        _gate_snapshot("in_progress", (("in_progress", "2026-10-19T10:00:00Z"),)),
        _gate_snapshot("in_progress", failed="Pre-commit checks"),
        _gate_snapshot(
            "in_progress",
            (("completed", "2026-10-19T10:00:00Z"), ("in_progress", "2026-10-19T10:05:00Z")),
        ),
    ],
    ids=["workflow-running", "with-a-failed-check", "newest-run-running"],
)
def test_merge_gate_reports_red_without_rereading_when_a_red_check_is_not_lagging(
    tmp_path, snapshot
):
    process = _run_merge_gate(tmp_path, [snapshot])
    assert process.returncode == 1, process.stdout + process.stderr
    assert _check_reads(tmp_path) == 1


def test_merge_gate_follows_the_newest_workflow_run_when_rereading(tmp_path):
    """An older running attempt does not stop a re-read once the newest run completed."""
    runs = (("in_progress", "2026-10-19T10:00:00Z"), ("completed", "2026-10-19T10:05:00Z"))
    process = _run_merge_gate(
        tmp_path, [_gate_snapshot("in_progress", runs), _gate_snapshot("completed", runs)]
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert _check_reads(tmp_path) == 2


@pytest.mark.parametrize(
    ("created_at", "fresh"),
    [
        ("2026-10-18T11:59:59Z", False),
        ("2026-10-18T12:00:00Z", False),
        ("2026-10-18T12:00:01Z", True),
    ],
)
def test_merge_gate_expires_original_workflow_after_24_hours(tmp_path, created_at, fresh):
    snapshot = _gate_snapshot("completed")
    lint = snapshot["runs"]["workflow_runs"][0]
    lint.update(
        created_at=created_at,
        run_attempt=2,
        run_started_at="2026-10-19T11:00:00Z",
        updated_at="2026-10-19T11:30:00Z",
    )
    snapshot["checks"]["check_runs"][1]["completed_at"] = "2026-10-19T11:30:00Z"
    process = _run_merge_gate(tmp_path, [snapshot])
    output = (tmp_path / "gate-output").read_text()
    assert (process.returncode == 0) == fresh, process.stdout + process.stderr
    assert f"freshness_failed={str(not fresh).lower()}" in output
    assert "api_failed=false" in output
    if fresh:
        assert "expires_at=2026-10-19T12:00:01Z" in output
    else:
        assert "`Pre-commit checks` (CI is at least 24 hours old" in output
        assert "update the branch to run fresh CI" in output
        assert _check_reads(tmp_path) == 1


@pytest.mark.parametrize("new_check", [False, True])
def test_merge_gate_ages_selected_check_suite_not_newest_workflow(tmp_path, new_check):
    snapshot = _gate_snapshot("completed")
    lint = snapshot["runs"]["workflow_runs"][0]
    lint["created_at"] = "2026-10-16T10:00:00Z"
    snapshot["runs"]["workflow_runs"].append(
        dict(lint, check_suite_id=999, created_at="2026-10-19T11:00:00Z")
    )
    if new_check:
        snapshot["checks"]["check_runs"].append(
            dict(snapshot["checks"]["check_runs"][1], id=1000, check_suite={"id": 999})
        )
    process = _run_merge_gate(tmp_path, [snapshot])
    assert (process.returncode == 0) == new_check, process.stdout + process.stderr
    assert (
        f"freshness_failed={str(not new_check).lower()}" in (tmp_path / "gate-output").read_text()
    )


@pytest.mark.parametrize(
    "fault",
    ["suite", "run", "created_at", "invalid_created_at", "invalid_calendar", "future_created_at"],
)
def test_merge_gate_fails_closed_without_valid_workflow_provenance(tmp_path, fault):
    snapshot = _gate_snapshot("completed")
    lint = snapshot["runs"]["workflow_runs"][0]
    if fault == "suite":
        del snapshot["checks"]["check_runs"][1]["check_suite"]
    elif fault == "run":
        snapshot["runs"]["workflow_runs"].remove(lint)
    elif fault == "created_at":
        del lint["created_at"]
    else:
        lint["created_at"] = {
            "invalid_created_at": "not-a-timestamp",
            "invalid_calendar": "2026-09-31T10:00:00Z",
            "future_created_at": "2026-10-20T00:00:00Z",
        }[fault]
    process = _run_merge_gate(tmp_path, [snapshot])
    output = (tmp_path / "gate-output").read_text()
    assert process.returncode == 1, process.stdout + process.stderr
    assert "freshness_failed=true" in output
    assert "`Pre-commit checks` (CI age could not be verified" in output


@pytest.mark.parametrize("endpoint", ["checks", "runs"])
def test_merge_gate_emits_freshness_failure_when_api_read_fails(tmp_path, endpoint):
    snapshot = _gate_snapshot("completed")
    snapshot["api_error"] = endpoint
    process = _run_merge_gate(tmp_path, [snapshot])
    output = (tmp_path / "gate-output").read_text()
    assert process.returncode == 1, process.stdout + process.stderr
    assert "freshness_failed=true" in output
    assert "GitHub API request failed; retry Merge Ready" in output
    assert "expires_at=\n" in output

    outputs = _parse_github_output(output)
    gate = _run_compute_gate(
        tmp_path,
        eval_outcome="failure",
        failed=outputs["failed"],
        freshness_failed=outputs["freshness_failed"],
        api_failed=outputs.get("api_failed", "false"),
        expires_at=outputs["expires_at"],
        dependency_required="false",
    )
    assert gate["state"] == "failure"
    assert gate["post_status"] == "true"
    assert gate["short_desc"] == "GitHub API request failed; retry Merge Ready"
    assert "update branch" not in gate["short_desc"]


def test_merge_gate_does_not_expire_dco_or_intentionally_skipped_checks(tmp_path):
    snapshot = _gate_snapshot("completed")
    dco = snapshot["checks"]["check_runs"][0]
    del dco["check_suite"]
    dco["completed_at"] = "2026-10-01T10:00:00Z"
    for check in snapshot["checks"]["check_runs"][2:]:
        check.update(conclusion="skipped", check_suite={"id": 999})
    process = _run_merge_gate(tmp_path, [snapshot])
    output = (tmp_path / "gate-output").read_text()
    assert process.returncode == 0, process.stdout + process.stderr
    assert "freshness_failed=false" in output
    assert "expires_at=2026-10-20T10:00:00Z" in output


@pytest.mark.parametrize("conclusion", ["success", "skipped", "no-run"])
def test_merge_gate_stale_workflow_cannot_vouch_for_absent_checks(tmp_path, conclusion):
    snapshot = _gate_snapshot("completed")
    integration = snapshot["runs"]["workflow_runs"][3]
    integration.update(created_at="2026-10-16T10:00:00Z", conclusion=conclusion)
    if conclusion == "no-run":
        snapshot["runs"]["workflow_runs"].remove(integration)
    process = _run_merge_gate(tmp_path, [snapshot])
    output = (tmp_path / "gate-output").read_text()
    stale = conclusion == "success"
    assert (process.returncode == 1) == stale, process.stdout + process.stderr
    assert f"freshness_failed={str(stale).lower()}" in output
    if stale:
        assert "`Integration (claude-sdk)` (CI is at least 24 hours old" in output


def test_merge_gate_expiry_includes_workflows_vouching_for_absent_checks(tmp_path):
    snapshot = _gate_snapshot("completed")
    snapshot["runs"]["workflow_runs"][3]["created_at"] = "2026-10-18T13:00:00Z"
    process = _run_merge_gate(tmp_path, [snapshot])
    assert process.returncode == 0, process.stdout + process.stderr
    assert "expires_at=2026-10-19T13:00:00Z" in (tmp_path / "gate-output").read_text()


@pytest.mark.parametrize(
    "fault",
    [
        "valid",
        "incompatible",
        "missing",
        "optional",
        "baseline",
        "context",
        "prerelease",
        "prerelease-outside-range",
    ],
)
def test_changed_npm_peer_gate_uses_candidate_lock_and_npm_semver(merged_repo, fault):
    repo, git = merged_repo
    lock = {
        "lockfileVersion": "9.0",
        "packages": {"storybook@1.0.0": {"peerDependencies": {"vite": "^8.0.0"}}},
        "snapshots": {"storybook@1.0.0": {"dependencies": {"vite": "8.1.0"}}},
    }
    if fault == "baseline":
        lock["snapshots"]["storybook@1.0.0"]["dependencies"]["vite"] = "7.0.0"
    path = repo / "pnpm-lock.yaml"
    path.write_text(yaml.safe_dump(lock))
    git("add", ".")
    git("commit", "-qm", "baseline peers")
    if fault != "baseline":
        old = "storybook@1.0.0"
        new = old if fault == "context" else "storybook@1.0.1"
        metadata = lock["packages"].pop(old)
        snapshot = lock["snapshots"].pop(old)
        lock["packages"][new] = metadata
        lock["snapshots"][new] = snapshot
        if fault in {"incompatible", "context"}:
            snapshot["dependencies"]["vite"] = "7.0.0"
        elif fault in {"missing", "optional"}:
            snapshot["dependencies"].clear()
            if fault == "optional":
                metadata["peerDependenciesMeta"] = {"vite": {"optional": True}}
        elif fault.startswith("prerelease"):
            snapshot["dependencies"]["vite"] = (
                "8.1.0-rc.1" if fault == "prerelease" else "9.0.0-rc.1"
            )
    path.write_text(yaml.safe_dump(lock))
    git("add", ".")
    git("commit", "--allow-empty", "-qm", "update peers")
    process = subprocess.run(
        [sys.executable, str(CI / "check_npm_peers.py"), "--base", "HEAD^1"],
        cwd=repo,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert (process.returncode == 0) == (
        fault in {"valid", "optional", "baseline", "prerelease"}
    ), process.stdout + process.stderr
