"""Run every pre-commit hook in CI, with independent groups in parallel."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / ".pre-commit-config.yaml"

# These hooks rewrite files. pre-commit treats any working-tree change during a
# hook as that hook's failure, so writers cannot share the tree with other hooks.
WRITER_HOOKS = (
    "ruff-check",
    "ruff-format",
    "web-prettier",
    "hello-extension-bundle",
    "android-ktlint-format",
    "web-ios-swift-format",
    "sync-version-py",
    "normalize-uv-lock-registry",
)

# File-rewriting hygiene hooks run after formatters so two hooks never edit
# the same path at once.
HYGIENE_HOOKS = (
    "trailing-whitespace",
    "end-of-file-fixer",
    "check-yaml",
    "check-merge-conflict",
    "check-added-large-files",
    "check-case-conflict",
    "mixed-line-ending",
)

# Read-only groups. web-tsc is the measured long pole, so it gets its own worker.
PARALLEL_GROUPS: dict[str, tuple[str, ...]] = {
    "web-tsc": ("web-tsc",),
    "python": (
        "reference-policy",
        "pyrefly",
        "no-global-asyncio-patch",
        "no-skipped-tests",
        "no-hardcoded-models",
        "custom-lint",
        "protobuf-bindings-fresh",
    ),
    "web": (
        "web-theme-palette-generation",
        "web-oxlint",
        "vscode-tsc",
        "web-extension-sdk-tsc",
        "hello-extension-tsc",
        "buf-lint",
    ),
    "android": (
        "android-ktlint-check",
        "web-ios-swift-lint",
    ),
}


def configured_hook_ids(config_path: Path = CONFIG) -> list[str]:
    """Return hook ids in config order."""
    config = yaml.safe_load(config_path.read_text())
    return [hook["id"] for repo in config["repos"] for hook in repo["hooks"]]


def partition_hooks(
    hook_ids: list[str],
) -> tuple[list[str], dict[str, list[str]], list[str], list[str]]:
    """Split configured hooks into writers, parallel readers, leftovers, and hygiene."""
    remaining = list(hook_ids)
    writers = [hook_id for hook_id in remaining if hook_id in WRITER_HOOKS]
    remaining = [hook_id for hook_id in remaining if hook_id not in WRITER_HOOKS]
    groups: dict[str, list[str]] = {}
    for name, members in PARALLEL_GROUPS.items():
        selected = [hook_id for hook_id in remaining if hook_id in members]
        if selected:
            groups[name] = selected
            remaining = [hook_id for hook_id in remaining if hook_id not in members]
    hygiene = [hook_id for hook_id in remaining if hook_id in HYGIENE_HOOKS]
    leftover = [hook_id for hook_id in remaining if hook_id not in HYGIENE_HOOKS]
    return writers, groups, leftover, hygiene


def tool_directories(root: Path = ROOT) -> list[Path]:
    """Return untracked tool directories that system hooks execute from."""
    found: list[Path] = []
    venv = root / ".venv"
    if venv.exists():
        found.append(Path(".venv"))
    for dirpath, dirnames, _filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in {".git", ".venv", "node_modules"}]
        if "node_modules" in os.listdir(dirpath):
            candidate = Path(dirpath) / "node_modules"
            if candidate.is_dir():
                found.append(candidate.relative_to(root))
    return found


def link_tool_directories(source_root: Path, destination_root: Path) -> None:
    """Point a writer worktree at the checkout's installed tools."""
    for relative in tool_directories(source_root):
        source = source_root / relative
        target = destination_root / relative
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)


def prepare_writer_checkout(root: Path = ROOT) -> Path:
    """Create a detached worktree so writers do not share the reader tree."""
    parent = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "precommit-ci"
    parent.mkdir(parents=True, exist_ok=True)
    checkout = parent / "writers"
    if checkout.exists():
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(checkout)],
            cwd=root,
            check=False,
        )
        if checkout.exists():
            shutil.rmtree(checkout)
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(checkout), "HEAD"],
        cwd=root,
        check=True,
    )
    try:
        link_tool_directories(root, checkout)
    except Exception:
        remove_writer_checkout(checkout, root)
        raise
    return checkout


def remove_writer_checkout(checkout: Path, root: Path = ROOT) -> None:
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(checkout)],
        cwd=root,
        check=False,
    )
    if checkout.exists():
        shutil.rmtree(checkout)


def _run_precommit(skip: list[str], log_path: Path, cwd: Path = ROOT) -> int:
    env = os.environ.copy()
    if skip:
        env["SKIP"] = ",".join(skip)
    else:
        env.pop("SKIP", None)
    with log_path.open("w", encoding="utf-8") as log_file:
        completed = subprocess.run(
            [sys.executable, "-m", "pre_commit", "run", "--all-files", "--show-diff-on-failure"],
            cwd=cwd,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            check=False,
        )
    return completed.returncode


def _print_log(name: str, log_path: Path) -> None:
    print(f"===== pre-commit group: {name} =====", flush=True)
    sys.stdout.write(log_path.read_text(encoding="utf-8"))
    sys.stdout.flush()


def _run_serial(
    name: str,
    members: list[str],
    hook_ids: list[str],
    log_dir: Path,
    cwd: Path = ROOT,
) -> int:
    if not members:
        return 0
    skip = [hook_id for hook_id in hook_ids if hook_id not in members]
    log_path = log_dir / f"{name}.log"
    returncode = _run_precommit(skip, log_path, cwd)
    _print_log(name, log_path)
    return returncode


def main() -> int:
    hook_ids = configured_hook_ids()
    writers, groups, leftover, hygiene = partition_hooks(hook_ids)
    covered = list(writers)
    covered.extend(hook_id for group in groups.values() for hook_id in group)
    covered.extend(leftover)
    covered.extend(hygiene)
    if sorted(covered) != sorted(hook_ids) or len(covered) != len(set(covered)):
        print("pre-commit CI runner did not partition every configured hook", file=sys.stderr)
        return 2

    log_dir = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "precommit-ci"
    log_dir.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [sys.executable, "-m", "pre_commit", "install-hooks"],
        cwd=ROOT,
        check=True,
    )

    failures = 0
    writer_members = [*writers, *leftover]
    writer_checkout = prepare_writer_checkout() if writer_members else None
    try:
        # Writers use their own worktree so a rewrite cannot fail a reader.
        # Unknown hooks stay with the writers: a new hook may rewrite files.
        with ThreadPoolExecutor(max_workers=max(1, len(groups) + 1)) as pool:
            futures = {}
            if writer_checkout is not None:
                skip = [hook_id for hook_id in hook_ids if hook_id not in writer_members]
                log_path = log_dir / "writers.log"
                futures[pool.submit(_run_precommit, skip, log_path, writer_checkout)] = (
                    "writers",
                    log_path,
                )
            for name, members in groups.items():
                skip = [hook_id for hook_id in hook_ids if hook_id not in members]
                log_path = log_dir / f"{name}.log"
                futures[pool.submit(_run_precommit, skip, log_path)] = (name, log_path)
            for future in as_completed(futures):
                name, log_path = futures[future]
                returncode = future.result()
                _print_log(name, log_path)
                if returncode != 0:
                    failures += 1
    finally:
        if writer_checkout is not None:
            remove_writer_checkout(writer_checkout)

    if _run_serial("hygiene", hygiene, hook_ids, log_dir) != 0:
        failures += 1

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
