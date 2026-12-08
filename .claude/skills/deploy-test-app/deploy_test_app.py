#!/usr/bin/env python3
"""Deploy an Omnigent checkout to the project's personal test Databricks App.

Every cloud call targets exactly one app and the resources dedicated to it.
The pinned values below are the only ones accepted; anything else, including
another app's Lakebase project, volume or bundle state, is refused before any
command runs. See SKILL.md next to this file for usage.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

APP_NAME = "daniel-omni-test-app"
PROFILE = "ai-oss-ecosystem-integration-testing"
WORKSPACE_ID = "3272836215725701"
LAKEBASE_PROJECT_ID = APP_NAME
LAKEBASE_PROJECT = f"projects/{LAKEBASE_PROJECT_ID}"
LAKEBASE_BRANCH = f"{LAKEBASE_PROJECT}/branches/production"
LAKEBASE_DATABASE = f"{LAKEBASE_BRANCH}/databases/databricks-postgres"
LAKEBASE_ENDPOINT = f"{LAKEBASE_BRANCH}/endpoints/primary"
POSTGRES_DATABASE_NAME = "databricks_postgres"
UC_CATALOG = "omnigents"
UC_SCHEMA_NAME = "daniel_omni_test_app"
UC_SCHEMA = f"{UC_CATALOG}.{UC_SCHEMA_NAME}"
UC_VOLUME_NAME = "artifacts"
VOLUME = f"{UC_SCHEMA}.{UC_VOLUME_NAME}"
DAB_TARGET = "prod"
BUNDLE_NAME = "omnigents"
BUNDLE_RESOURCE_KEY = "omnigents"
DEFAULT_FEATURES = "usage_page,workflows"
DEFAULT_COMPUTE_SIZE = "MEDIUM"

# Other apps in the same workspace. Exact pins already refuse these; naming
# them gives a clear error when someone copies another app's settings.
FOREIGN_APP_NAMES = frozenset(
    {"omnigent-ticket-board", "omnigents", "omnigent-repro", "omnigent-work-views"}
)
FOREIGN_RESOURCE_PREFIXES = (
    "projects/omnigent-ticket-board",
    "projects/omnigents/",
    "projects/omnigent-repro",
    "projects/omnigent-work-views",
    "projects/omnigent-daniel",
    "omnigents.ticket_board.",
    "omnigents.default.",
    "omnigents.omnigent_repro.",
    "omnigents.work_views.",
    "omnigents.omnigent_daniel.",
)

DEFAULT_INTERNAL_REPO = Path.home() / "omnigent-internal"
CACHE_ROOT = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / (
    "omnigent-test-app-deploys"
)
APP_CACHE = CACHE_ROOT / APP_NAME
KEEP_STAGES = 2

# Never let ambient credentials or bundle variables pick the target.
ENV_VARS_TO_CLEAR = (
    "DATABRICKS_TOKEN",
    "DATABRICKS_HOST",
    "DATABRICKS_CLIENT_ID",
    "DATABRICKS_CLIENT_SECRET",
    "DATABRICKS_CONFIG_PROFILE",
    "DATABRICKS_CONFIG_FILE",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "CODEX",
    "CLAUDE_CODE",
    "VIRTUAL_ENV",
    "UV_PROJECT_ENVIRONMENT",
)
REQUIRED_INFO_FLAGS = (
    "features.workflows",
    "features.usage_page",
    "features.project_kanban",
    "workflows",
    "session_journal",
    "project_tickets",
    "project_ticket_stages",
)


class GuardError(SystemExit):
    """Raised when a value would point a command at anything but the test app."""

    def __init__(self, message: str) -> None:
        super().__init__(f"REFUSED: {message}")


@dataclass(frozen=True)
class Target:
    """Every value that decides where a deploy lands."""

    app_name: str = APP_NAME
    profile: str = PROFILE
    lakebase_branch: str = LAKEBASE_BRANCH
    lakebase_database: str = LAKEBASE_DATABASE
    volume_name: str = VOLUME
    dab_target: str = DAB_TARGET


PINNED = Target()


def _log(message: str) -> None:
    print(f"[deploy-test-app] {message}", flush=True)


def check_target(target: Target) -> None:
    """Refuse any target that is not exactly this app and its own resources."""
    if target.app_name in FOREIGN_APP_NAMES:
        raise GuardError(f"app {target.app_name!r} belongs to another deployment")
    for field, value in asdict(target).items():
        for prefix in FOREIGN_RESOURCE_PREFIXES:
            if value.startswith(prefix):
                raise GuardError(f"{field}={value!r} belongs to another app ({prefix}...)")
        pinned = getattr(PINNED, field)
        if value != pinned:
            raise GuardError(f"{field} must be exactly {pinned!r}, got {value!r}")


_ARGV_FIELDS = {
    "--app-name": "app_name",
    "--profile": "profile",
    "--lakebase-branch": "lakebase_branch",
    "--lakebase-database": "lakebase_database",
    "--volume-name": "volume_name",
    "--target": "dab_target",
}


def check_deploy_argv(argv: Sequence[str]) -> None:
    """Re-check the deploy.py command line that is about to run."""
    values: dict[str, str] = {}
    for index, arg in enumerate(argv):
        if arg in _ARGV_FIELDS:
            if index + 1 >= len(argv):
                raise GuardError(f"{arg} has no value")
            field = _ARGV_FIELDS[arg]
            if field in values:
                raise GuardError(f"{arg} is given more than once")
            values[field] = argv[index + 1]
        elif arg.split("=", 1)[0] in _ARGV_FIELDS:
            raise GuardError(f"use '{arg.split('=', 1)[0]} VALUE', not {arg!r}")
    missing = sorted(set(_ARGV_FIELDS.values()) - set(values))
    if missing:
        raise GuardError(f"deploy command is missing {', '.join(missing)}")
    check_target(Target(**values))


def check_bundle_config(text: str) -> None:
    """Refuse a bundle whose state path or app name is not keyed by app_name."""
    if not re.search(rf"^bundle:\s*\n\s+(?:#.*\n\s+)*name:\s*{BUNDLE_NAME}\s*$", text, re.M):
        raise GuardError(f"databricks.yml bundle name is not {BUNDLE_NAME!r}")
    root_paths = re.findall(r"^\s*root_path:\s*(\S+)\s*$", text, re.M)
    if not root_paths:
        raise GuardError("databricks.yml declares no workspace.root_path")
    for root_path in root_paths:
        if not root_path.endswith("/${var.app_name}"):
            raise GuardError(f"bundle root_path {root_path!r} is not per-app")
    if not re.search(
        rf"^\s+{BUNDLE_RESOURCE_KEY}:\s*\n\s+name:\s*\$\{{var\.app_name\}}", text, re.M
    ):
        raise GuardError(f"apps.{BUNDLE_RESOURCE_KEY}.name is not ${{var.app_name}}")
    if not re.search(rf"^  {DAB_TARGET}-no-otel:\s*$", text, re.M):
        raise GuardError(f"databricks.yml has no {DAB_TARGET}-no-otel target")


def app_names_in_state(state: object) -> set[str]:
    """Return the names of every app a bundle state file tracks."""
    names: set[str] = set()
    if isinstance(state, dict):
        if state.get("type") == "databricks_app":
            for instance in state.get("instances") or []:
                name = (instance.get("attributes") or {}).get("name")
                if name:
                    names.add(name)
        for key, value in state.items():
            if key.startswith("resources.apps.") and isinstance(value, dict):
                # Direct-engine state: "__id__" is the app name it manages.
                for name in (value.get("__id__"), (value.get("state") or {}).get("name")):
                    if name:
                        names.add(name)
            names |= app_names_in_state(value)
    elif isinstance(state, list):
        for item in state:
            names |= app_names_in_state(item)
    return names


def strip_wheel_ignores(text: str) -> str:
    """Drop .gitignore rules for wheels so bundle sync uploads deploy.py's wheels."""
    return "".join(line for line in text.splitlines(keepends=True) if "*.whl" not in line)


def check_expected_resources(resources: list[dict]) -> None:
    """Refuse an app wired to anything other than its own Lakebase and volume."""
    for resource in resources:
        postgres = resource.get("postgres")
        if postgres and (
            postgres.get("branch") != LAKEBASE_BRANCH
            or postgres.get("database") != LAKEBASE_DATABASE
        ):
            raise GuardError(f"app is wired to a foreign Lakebase resource: {postgres}")
        securable = resource.get("uc_securable")
        if securable and securable.get("securable_full_name") != VOLUME:
            raise GuardError(f"app is wired to a foreign UC securable: {securable}")
        if resource.get("database") or resource.get("secret"):
            raise GuardError(f"app has an unexpected resource: {resource}")


def expected_app_resources() -> list[dict]:
    return [
        {
            "name": "postgres",
            "postgres": {
                "branch": LAKEBASE_BRANCH,
                "database": LAKEBASE_DATABASE,
                "permission": "CAN_CONNECT_AND_CREATE",
            },
        },
        {
            "name": "artifact_volume",
            "uc_securable": {
                "securable_full_name": VOLUME,
                "securable_type": "VOLUME",
                "permission": "WRITE_VOLUME",
            },
        },
    ]


# ---------------------------------------------------------------- CLI helpers


def clean_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ENV_VARS_TO_CLEAR and not key.startswith("BUNDLE_VAR_")
    }
    # The SDK skips a `databricks` on PATH under 1 MB as the legacy CLI, which
    # also rejects small wrapper scripts; an explicit path bypasses that check.
    cli = shutil.which("databricks", path=env.get("PATH"))
    if cli and "DATABRICKS_CLI_PATH" not in env:
        env["DATABRICKS_CLI_PATH"] = str(Path(cli).resolve())
    return env


def databricks(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run the Databricks CLI, always with the pinned profile."""
    command = ["databricks", *args, "--profile", PROFILE]
    result = subprocess.run(command, env=clean_env(), capture_output=True, text=True)
    if check and result.returncode != 0:
        raise SystemExit(
            f"databricks {' '.join(args[:3])} failed:\n{result.stderr}{result.stdout}"
        )
    return result


def databricks_json(*args: str) -> object | None:
    """Return parsed JSON output, or None when the resource does not exist."""
    result = databricks(*args, "-o", "json", check=False)
    if result.returncode != 0:
        text = (result.stderr + result.stdout).lower()
        if any(
            marker in text
            for marker in ("does not exist", "doesn't exist", "not found", "not_found")
        ):
            return None
        raise SystemExit(f"databricks {' '.join(args)} failed:\n{result.stderr}{result.stdout}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def get_app() -> dict:
    app = databricks_json("apps", "get", APP_NAME)
    if not isinstance(app, dict):
        raise SystemExit(f"app {APP_NAME!r} does not exist; the owner creates it (see SKILL.md)")
    return app


def check_app_identity(app: dict) -> None:
    """Refuse unless the profile reaches this app in the pinned workspace."""
    if app.get("name") != APP_NAME:
        raise GuardError(f"apps get returned {app.get('name')!r}")
    url = app.get("url") or ""
    if not re.match(rf"^https://{re.escape(APP_NAME)}-{WORKSPACE_ID}\.", url):
        raise GuardError(f"app URL {url!r} is not in workspace {WORKSPACE_ID}")


def current_user() -> str:
    me = databricks_json("current-user", "me")
    if not isinstance(me, dict) or not me.get("userName"):
        raise SystemExit("could not resolve the current user for the profile")
    return me["userName"]


def bundle_root(user_name: str) -> str:
    return f"/Workspace/Users/{user_name}/.bundle/{BUNDLE_NAME}/{APP_NAME}"


def check_remote_state(user_name: str) -> None:
    """Refuse if this app's bundle state tracks any other app."""
    state_dir = f"{bundle_root(user_name)}/state"
    listing = databricks_json("workspace", "list", state_dir)
    if listing is None:
        _log(f"no bundle state at {state_dir} yet (first deploy)")
        return
    for entry in listing if isinstance(listing, list) else []:
        path = entry.get("path", "")
        if not path.endswith((".tfstate", ".json")):
            continue
        exported = databricks("workspace", "export", path, "--format", "AUTO", check=False)
        if exported.returncode != 0:
            raise SystemExit(f"could not read bundle state {path}:\n{exported.stderr}")
        try:
            state = json.loads(exported.stdout)
        except json.JSONDecodeError:
            continue
        names = app_names_in_state(state)
        foreign = names - {APP_NAME}
        if foreign:
            raise GuardError(f"bundle state {path} tracks other apps: {sorted(foreign)}")
        if names:
            _log(f"bundle state {path} tracks only {APP_NAME}")


def check_deployed_source(app: dict, user_name: str) -> None:
    expected = f"{bundle_root(user_name)}/files/src"
    for key in ("default_source_code_path",):
        path = app.get(key)
        if path and path != expected:
            raise GuardError(f"app {key} {path!r} is not this app's bundle ({expected})")


# ------------------------------------------------------------------ staging


@dataclass
class Source:
    description: str
    commit: str
    dirty: bool


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _extract_archive(repo: Path, ref: str, dest: Path, *paths: str) -> None:
    with tempfile.TemporaryFile() as archive:
        subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", ref, *paths],
            check=True,
            stdout=archive,
        )
        archive.seek(0)
        with tarfile.open(fileobj=archive) as tar:
            tar.extractall(dest, filter="tar")


def stage_from_worktree(worktree: Path, dest: Path) -> Source:
    """Copy the worktree's tracked and untracked, non-ignored files."""
    root = Path(git(worktree, "rev-parse", "--show-toplevel"))
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    copied = 0
    for raw in listed:
        if not raw:
            continue
        relative = raw.decode()
        source = root / relative
        if not source.is_symlink() and not source.exists():
            continue  # deleted in the working tree
        if source.is_dir() and not source.is_symlink():
            continue  # submodule or nested repo
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
        copied += 1
    commit = git(root, "rev-parse", "HEAD")
    dirty = bool(git(root, "status", "--porcelain"))
    _log(f"copied {copied} files from {root} (HEAD {commit[:12]}{', dirty' if dirty else ''})")
    return Source(description=f"worktree {root}", commit=commit, dirty=dirty)


def stage_from_ref(repo: Path, ref: str, dest: Path) -> Source:
    commit = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    _extract_archive(repo, commit, dest)
    _log(f"extracted {ref} ({commit[:12]}) from {repo}")
    return Source(description=f"ref {ref} of {repo}", commit=commit, dirty=False)


def overlay_deploy_scripts(internal_repo: Path, internal_ref: str, stage: Path) -> str:
    """Replace deploy/databricks with the committed internal copy."""
    commit = git(internal_repo, "rev-parse", "--verify", f"{internal_ref}^{{commit}}")
    with tempfile.TemporaryDirectory() as scratch:
        _extract_archive(internal_repo, commit, Path(scratch), "deploy/databricks")
        shutil.rmtree(stage / "deploy" / "databricks", ignore_errors=True)
        (stage / "deploy").mkdir(exist_ok=True)
        shutil.move(Path(scratch) / "deploy" / "databricks", stage / "deploy" / "databricks")
    _log(f"overlaid deploy/databricks from {internal_repo} at {commit[:12]}")
    return commit


def ensure_pnpm(stage: Path, env: dict[str, str]) -> None:
    """Expose pnpm through corepack when it is not installed."""
    node = shutil.which("node", path=env.get("PATH"))
    if not node:
        raise SystemExit("node is required (22 LTS or newer)")
    major = int(
        subprocess.run([node, "--version"], capture_output=True, text=True)
        .stdout[1:]
        .split(".")[0]
    )
    if major < 22:
        raise SystemExit(f"node {major} is too old; Omnigent needs Node 22 LTS or newer")
    if shutil.which("pnpm", path=env.get("PATH")):
        return
    if not shutil.which("corepack", path=env.get("PATH")):
        raise SystemExit("pnpm is not installed and corepack is unavailable")
    shim_dir = stage / ".deploy-bin"
    shim_dir.mkdir(exist_ok=True)
    shim = shim_dir / "pnpm"
    shim.write_text('#!/bin/sh\nexec corepack pnpm "$@"\n')
    shim.chmod(0o755)
    env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"
    _log("pnpm not on PATH; using a corepack shim")


RUN_DEPLOY = Path(__file__).resolve().parent / "run_deploy.py"


def build_deploy_argv(features: str, compute_size: str) -> list[str]:
    return [
        "uv",
        "run",
        "--no-sync",
        "python",
        str(RUN_DEPLOY),
        "deploy/databricks/deploy.py",
        "--app-name",
        APP_NAME,
        "--profile",
        PROFILE,
        "--lakebase-branch",
        LAKEBASE_BRANCH,
        "--lakebase-database",
        LAKEBASE_DATABASE,
        "--volume-name",
        VOLUME,
        "--compute-size",
        compute_size,
        "--target",
        DAB_TARGET,
        "--otel-table-schema",
        UC_SCHEMA,
        "--features",
        features,
        "--no-otel",
        "--allow-dirty",
    ]


@contextlib.contextmanager
def deploy_lock() -> Iterator[None]:
    APP_CACHE.mkdir(parents=True, exist_ok=True)
    with open(APP_CACHE / "deploy.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another deploy of this app is running on this machine") from None
        yield


def prune_stages(keep: Path) -> None:
    stages = sorted(
        (path for path in APP_CACHE.glob("stage-*") if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for old in [path for path in stages if path != keep][KEEP_STAGES - 1 :]:
        if old.resolve().parent != APP_CACHE.resolve():
            continue
        shutil.rmtree(old, ignore_errors=True)
        _log(f"removed old stage {old}")


# ------------------------------------------------------------- verification


def bearer_token() -> str:
    token = databricks_json("auth", "token")
    if not isinstance(token, dict) or not token.get("access_token"):
        raise SystemExit("could not get an OAuth token; run: databricks auth login --profile ...")
    return token["access_token"]


def http_get(url: str, token: str, timeout: float = 30) -> tuple[int, str, str]:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode(errors="replace")
            return response.status, response.headers.get("content-type", ""), body
    except urllib.error.HTTPError as error:
        return (
            error.code,
            error.headers.get("content-type", ""),
            error.read().decode(errors="replace"),
        )


def _lookup(payload: dict, dotted: str) -> object:
    value: object = payload
    for part in dotted.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def verify(wait_seconds: int = 0) -> bool:
    checks: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{f'  ({detail})' if detail else ''}")

    deadline = time.monotonic() + wait_seconds
    while True:
        app = get_app()
        state = (app.get("app_status") or {}).get("state")
        if state == "RUNNING" or time.monotonic() >= deadline:
            break
        time.sleep(10)
    check_app_identity(app)
    user_name = current_user()
    deployment = app.get("active_deployment") or {}
    print(f"Verifying {app['url']}")
    record("app RUNNING", state == "RUNNING", str(state))
    compute = (app.get("compute_status") or {}).get("state")
    record("compute ACTIVE", compute == "ACTIVE", f"{compute}, size {app.get('compute_size')}")
    record(
        "active deployment SUCCEEDED",
        (deployment.get("status") or {}).get("state") == "SUCCEEDED",
        str(deployment.get("deployment_id")),
    )
    expected_src = f"{bundle_root(user_name)}/files/src"
    record(
        "deployed from this app's bundle",
        deployment.get("source_code_path") == expected_src,
        str(deployment.get("source_code_path")),
    )
    resources = {r.get("name"): r for r in app.get("resources") or []}
    record(
        "own Lakebase + volume attached",
        [resources.get(r["name"]) for r in expected_app_resources()] == expected_app_resources(),
    )

    token = bearer_token()
    base = app["url"].rstrip("/")
    status, _, body = http_get(f"{base}/health", token)
    record("GET /health", status == 200, f"HTTP {status} {body[:80]!r}")
    status, _, body = http_get(f"{base}/v1/info", token)
    info = json.loads(body) if status == 200 else {}
    record("GET /v1/info", status == 200, f"server {info.get('server_version')}")
    for flag in REQUIRED_INFO_FLAGS:
        record(f"/v1/info {flag}", _lookup(info, flag) is True, str(_lookup(info, flag)))
    status, content_type, body = http_get(f"{base}/", token)
    record("GET / serves the SPA", status == 200 and "html" in content_type, f"HTTP {status}")
    assets = re.findall(r'(?:src|href)="(/assets/[^"]+\.(?:js|css))"', body)
    record("SPA references assets", bool(assets), f"{len(assets)} found")
    for asset in assets[:3]:
        asset_status, _, _ = http_get(f"{base}{asset}", token)
        record(f"GET {asset}", asset_status == 200, f"HTTP {asset_status}")
    status, _, body = http_get(f"{base}/v1/projects", token)
    record("GET /v1/projects", status == 200, f"HTTP {status}")
    failed = [name for name, ok, _ in checks if not ok]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    return not failed


# ---------------------------------------------------------------- commands


def _check_assertion_flags(args: argparse.Namespace) -> None:
    """Fail if a caller asked for any target other than the pinned one."""
    check_target(
        Target(
            app_name=args.app_name or APP_NAME,
            profile=args.profile or PROFILE,
            lakebase_branch=args.lakebase_branch or LAKEBASE_BRANCH,
            lakebase_database=args.lakebase_database or LAKEBASE_DATABASE,
            volume_name=args.volume_name or VOLUME,
        )
    )


def preflight() -> tuple[dict, str]:
    """Read-only checks that the cloud side is this app and only this app."""
    check_target(PINNED)
    app = get_app()
    check_app_identity(app)
    check_expected_resources(app.get("resources") or [])
    user_name = current_user()
    check_deployed_source(app, user_name)
    check_remote_state(user_name)
    if databricks_json("postgres", "get-branch", LAKEBASE_BRANCH) is None:
        raise SystemExit(f"{LAKEBASE_BRANCH} is missing; run the provision command first")
    if databricks_json("volumes", "read", VOLUME) is None:
        raise SystemExit(f"{VOLUME} is missing; run the provision command first")
    if not app.get("resources"):
        raise SystemExit("app has no resources attached; run the provision command first")
    return app, user_name


def latest_stage() -> Path:
    """Return the newest stage that holds built wheels and a deploy record."""
    stages = sorted(
        (
            path
            for path in APP_CACHE.glob("stage-*")
            if (path / "DEPLOY_RECORD.json").is_file() and any((path / "dist").glob("*.whl"))
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not stages:
        raise SystemExit("no reusable stage with built wheels; run a full deploy")
    return stages[0]


def prepare_stage(args: argparse.Namespace) -> tuple[Path, dict]:
    """Copy the source, overlay the deploy scripts and install deploy deps."""
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    stage = APP_CACHE / f"stage-{stamp}"
    stage.mkdir(parents=True)
    _log(f"staging in {stage}")
    if args.ref:
        source = stage_from_ref(Path(args.repo).expanduser(), args.ref, stage)
    else:
        source = stage_from_worktree(Path(args.worktree or os.getcwd()).expanduser(), stage)
    internal_commit = overlay_deploy_scripts(
        Path(args.internal_repo).expanduser(), args.internal_ref, stage
    )
    deploy_dir = stage / "deploy" / "databricks"
    if (deploy_dir / ".databricks").exists():
        raise GuardError("staged bundle has a local .databricks cache")
    gitignore = stage / ".gitignore"
    if gitignore.exists():
        gitignore.write_text(strip_wheel_ignores(gitignore.read_text()))
    _log("uv sync --extra databricks (web UI build deferred to build.sh)")
    subprocess.run(
        ["uv", "sync", "--extra", "databricks"],
        cwd=stage,
        env={**clean_env(), "OMNIGENT_SKIP_WEB_UI": "true"},
        check=True,
    )
    record = {
        "app": APP_NAME,
        "source": source.description,
        "commit": source.commit,
        "dirty": source.dirty,
        "deploy_scripts_commit": internal_commit,
        "built_at": stamp,
        "stage": str(stage),
    }
    return stage, record


def command_deploy(args: argparse.Namespace) -> int:
    _check_assertion_flags(args)
    if args.ref and args.worktree:
        raise SystemExit("pass --worktree or --ref, not both")
    if args.reuse_stage and (args.ref or args.worktree):
        raise SystemExit("--reuse-stage redeploys the last build; don't pass a source")
    with deploy_lock():
        preflight()
        if args.reuse_stage:
            stage = latest_stage()
            record = json.loads((stage / "DEPLOY_RECORD.json").read_text())
            # Only this app ever deploys from these stages; remote state is the truth.
            shutil.rmtree(stage / "deploy" / "databricks" / ".databricks", ignore_errors=True)
            # Resolve afresh, as a full deploy would; uv otherwise keeps old pins.
            (stage / "deploy" / "databricks" / "src" / "uv.lock").unlink(missing_ok=True)
            _log(f"reusing the wheels built in {stage} ({record['commit'][:12]})")
        else:
            stage, record = prepare_stage(args)
        check_bundle_config((stage / "deploy" / "databricks" / "databricks.yml").read_text())
        argv = build_deploy_argv(args.features, args.compute_size)
        if args.reuse_stage:
            argv.append("--skip-build")
        check_deploy_argv(argv)
        record |= {"features": args.features, "compute_size": args.compute_size}
        (stage / "DEPLOY_RECORD.json").write_text(json.dumps(record, indent=2) + "\n")
        if args.dry_run:
            _log("dry run; would run: " + " ".join(argv))
            return 0
        env = clean_env()
        ensure_pnpm(stage, env)
        _log("running: " + " ".join(argv))
        subprocess.run(argv, cwd=stage, env=env, check=True)
        app = get_app()
        record["deployment_id"] = (app.get("active_deployment") or {}).get("deployment_id")
        record["deployed_at"] = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
        (APP_CACHE / "last-deploy.json").write_text(json.dumps(record, indent=2) + "\n")
        prune_stages(keep=stage)
    ok = verify(wait_seconds=180)
    return 0 if ok else 1


def command_verify(args: argparse.Namespace) -> int:
    _check_assertion_flags(args)
    return 0 if verify(wait_seconds=args.wait) else 1


def command_provision(args: argparse.Namespace) -> int:
    """Idempotently create this app's own resources. Never deletes anything."""
    _check_assertion_flags(args)
    check_target(PINNED)
    app = get_app()
    check_app_identity(app)
    check_expected_resources(app.get("resources") or [])

    project = databricks_json("postgres", "get-project", LAKEBASE_PROJECT)
    if project is None:
        _log(f"creating Lakebase project {LAKEBASE_PROJECT}")
        databricks("postgres", "create-project", LAKEBASE_PROJECT_ID, "--json", "{}", "-o", "json")
    else:
        _log(f"Lakebase project {LAKEBASE_PROJECT} exists")
    for _ in range(60):
        endpoint = databricks_json("postgres", "get-endpoint", LAKEBASE_ENDPOINT)
        if isinstance(endpoint, dict) and (endpoint.get("status") or {}).get("current_state") in (
            "ACTIVE",
            "IDLE",
        ):
            break
        time.sleep(5)
    else:
        raise SystemExit(f"{LAKEBASE_ENDPOINT} did not become ACTIVE")
    database = databricks_json("postgres", "get-database", LAKEBASE_DATABASE)
    if database is None:
        raise SystemExit(
            f"{LAKEBASE_DATABASE} not found; inspect list-databases {LAKEBASE_BRANCH}"
        )
    _log(f"Lakebase branch, endpoint and database ready under {LAKEBASE_PROJECT}")

    if databricks_json("schemas", "get", UC_SCHEMA) is None:
        _log(f"creating schema {UC_SCHEMA}")
        databricks(
            "schemas",
            "create",
            UC_SCHEMA_NAME,
            UC_CATALOG,
            "--comment",
            f"Artifacts for the {APP_NAME} Databricks App",
        )
    else:
        _log(f"schema {UC_SCHEMA} exists")
    if databricks_json("volumes", "read", VOLUME) is None:
        _log(f"creating managed volume {VOLUME}")
        databricks("volumes", "create", UC_CATALOG, UC_SCHEMA_NAME, UC_VOLUME_NAME, "MANAGED")
    else:
        _log(f"volume {VOLUME} exists")

    current = {r.get("name"): r for r in app.get("resources") or []}
    if [current.get(r["name"]) for r in expected_app_resources()] != expected_app_resources():
        _log(f"attaching Lakebase + volume resources to {APP_NAME}")
        body = {
            "update_mask": "resources",
            "app": {"name": APP_NAME, "resources": expected_app_resources()},
        }
        databricks("apps", "create-update", APP_NAME, "--json", json.dumps(body))
    else:
        _log("app resources already attached")
    app = get_app()
    check_expected_resources(app.get("resources") or [])

    with tempfile.TemporaryDirectory() as scratch:
        internal = Path(args.internal_repo).expanduser()
        _extract_archive(
            internal, args.internal_ref, Path(scratch), "deploy/databricks/grant_sp_perms.py"
        )
        script = Path(scratch) / "deploy" / "databricks" / "grant_sp_perms.py"
        _log(f"granting Lakebase public-schema privileges to {APP_NAME}'s service principal")
        subprocess.run(
            [
                "uv",
                "run",
                "--no-project",
                "--with",
                "psycopg[binary]",
                "--with",
                "databricks-sdk",
                "python",
                str(script),
                "--app-name",
                APP_NAME,
                "--lakebase-endpoint",
                LAKEBASE_ENDPOINT,
                "--database",
                POSTGRES_DATABASE_NAME,
                "--profile",
                PROFILE,
            ],
            cwd=scratch,
            env=clean_env(),
            check=True,
        )
    _log("provisioned; next: deploy")
    return 0


def _add_assertion_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("target assertions (must equal the pinned values)")
    group.add_argument("--app-name")
    group.add_argument("--profile")
    group.add_argument("--lakebase-branch")
    group.add_argument("--lakebase-database")
    group.add_argument("--volume-name")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    deploy = commands.add_parser("deploy", help="build and deploy a worktree or ref")
    deploy.add_argument("--worktree", help="worktree to deploy as-is (default: current dir)")
    deploy.add_argument("--ref", help="committed branch, tag or SHA to deploy instead")
    deploy.add_argument("--repo", default=os.getcwd(), help="git repo that holds --ref")
    deploy.add_argument("--features", default=DEFAULT_FEATURES)
    deploy.add_argument(
        "--compute-size", default=DEFAULT_COMPUTE_SIZE, choices=["MEDIUM", "LARGE"]
    )
    deploy.add_argument("--internal-repo", default=str(DEFAULT_INTERNAL_REPO))
    deploy.add_argument("--internal-ref", default="HEAD")
    deploy.add_argument("--dry-run", action="store_true", help="stage and check, don't deploy")
    deploy.add_argument(
        "--reuse-stage",
        action="store_true",
        help="redeploy the newest stage's wheels without rebuilding",
    )
    _add_assertion_flags(deploy)
    deploy.set_defaults(handler=command_deploy)

    check = commands.add_parser("verify", help="check the running app")
    check.add_argument("--wait", type=int, default=0, help="seconds to wait for RUNNING")
    _add_assertion_flags(check)
    check.set_defaults(handler=command_verify)

    provision = commands.add_parser("provision", help="first-time resource setup")
    provision.add_argument("--internal-repo", default=str(DEFAULT_INTERNAL_REPO))
    provision.add_argument("--internal-ref", default="HEAD")
    _add_assertion_flags(provision)
    provision.set_defaults(handler=command_provision)

    import watch_test_app

    watch_test_app.add_watch_commands(commands)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    # watch_test_app imports this module by name; share this instance with it.
    sys.modules.setdefault("deploy_test_app", sys.modules[__name__])
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    args = parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
