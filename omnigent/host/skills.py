"""Host-owned menu discovery for directories and session agent bundles."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from omnigent.harness_aliases import harness_account_key
from omnigent.host.frames import HostSkillsFrame
from omnigent.memory_availability import MEMORY_HEADER, without_memory_tools
from omnigent.spec import load
from omnigent.spec.skill_sources import (
    resolve_harness_skills,
    resolve_session_skills,
    skill_source_context_from_env,
)
from omnigent.spec.types import AgentSpec, SkillSpec

SKILLS_CACHE_TTL_SECONDS = 60.0
# Incomplete catalogs stay cached just long enough to absorb bursts of requests
# while a source keeps failing, and short enough that Retry rescans soon.
INCOMPLETE_CATALOG_TTL_SECONDS = 5.0
_MAX_CACHED_CATALOGS = 128


def _git(root: Path, *args: str, input_data: bytes | None = None) -> bytes:
    """Read Git metadata without changing the selected checkout."""
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            capture_output=True,
            input=input_data,
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Unable to read the worktree base revision") from exc


def _base_revision(root: Path, ref: str) -> tuple[Path, str]:
    repo = Path(_git(root, "rev-parse", "--show-toplevel").decode().strip())
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    return repo, commit.decode().strip()


@contextmanager
def _base_skill_workspace(
    root: Path, repo: Path, commit: str, warnings: list[str]
) -> Iterator[Path]:
    """Materialize the base's project skill sources in an isolated directory."""
    relative = root.relative_to(repo)
    if relative != Path("."):
        kind = _git(repo, "cat-file", "-t", f"{commit}:{relative.as_posix()}").strip()
        if kind != b"tree":
            raise ValueError("The selected directory is absent from the worktree base")
    candidates: list[str] = []
    for directory in (relative, *relative.parents):
        for source in (
            ".agents/skills",
            ".claude/skills",
            ".claude/commands",
            ".claude/settings.json",
            ".claude/settings.local.json",
            ".codex/config.toml",
        ):
            candidates.append((directory / source).as_posix())
    entries = _git(repo, "ls-tree", "-r", "-z", "-l", commit, "--", *candidates)
    files: list[tuple[str, str, str]] = []
    total_size = 0
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, _, object_id, size = metadata.split()
        path = os.fsdecode(raw_path)
        source_path = f"/{path}"
        metadata_file = source_path.endswith(
            (
                "/SKILL.md",
                "/.claude/settings.json",
                "/.claude/settings.local.json",
                "/.codex/config.toml",
            )
        )
        command_file = "/.claude/commands/" in source_path and source_path.endswith(".md")
        if not (metadata_file or command_file or mode == b"120000"):
            continue
        total_size += int(size) if size.isdigit() else 0
        files.append((path, mode.decode(), object_id.decode()))
    if len(files) > 4096 or total_size > 16 * 1024 * 1024:
        raise ValueError("Worktree skill metadata exceeds the preview limit")
    with tempfile.TemporaryDirectory(prefix="host-skill-base-") as temp:
        snapshot = Path(temp)
        links: list[tuple[Path, str]] = []
        blob_input = b"".join(object_id.encode() + b"\n" for _, _, object_id in files)
        blobs = io.BytesIO(_git(repo, "cat-file", "--batch", input_data=blob_input))
        for path, mode, object_id in files:
            destination = snapshot / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            header = blobs.readline().split()
            if len(header) != 3 or header[0] != object_id.encode() or header[1] != b"blob":
                raise ValueError("Unable to read the worktree skill metadata")
            size = int(header[2])
            content = blobs.read(size)
            if len(content) != size or blobs.read(1) != b"\n":
                raise ValueError("Unable to read the worktree skill metadata")
            if mode == "120000":
                links.append((destination, os.fsdecode(content)))
            else:
                destination.write_bytes(content)
        for destination, target in links:
            try:
                inside = not Path(target).is_absolute() and (
                    destination.parent / target
                ).resolve().is_relative_to(snapshot)
            except (OSError, RuntimeError):
                inside = False
            if inside:
                destination.symlink_to(target)
            else:
                warnings.append(
                    "A skill source link outside the base snapshot could not be previewed."
                )
        (snapshot / ".git").mkdir()
        workspace = snapshot / relative
        workspace.mkdir(parents=True, exist_ok=True)
        yield workspace


def _subagent_bundle(spec: AgentSpec, directory: Path, name: str) -> tuple[AgentSpec, Path]:
    """Find a child's actual bundle directory, including nested sub-agents."""
    if spec.name == name:
        return spec, directory
    for child in spec.sub_agents:
        segment = child.source_rel_dir
        if not segment or segment in (".", "..") or Path(segment).parts != (segment,):
            continue
        try:
            return _subagent_bundle(child, directory / "agents" / segment, name)
        except LookupError:
            continue
    raise LookupError(f"Sub-agent {name!r} is absent from the session bundle")


class HostSkillDiscovery:
    """Cache catalogs and serialize scans off the host's event loop."""

    def __init__(self, fetch_bundle: Callable[[HostSkillsFrame], httpx.Response]) -> None:
        self._fetch_bundle = fetch_bundle
        self._lock = threading.Lock()
        # Each entry: expiry, catalog, and the warnings that make the catalog incomplete.
        self._cache: OrderedDict[
            tuple[str | tuple[str, ...] | bool | None, ...],
            tuple[float, list[dict[str, str]], list[str]],
        ] = OrderedDict()

    def discover(
        self, frame: HostSkillsFrame, root: Path, *, warnings: list[str] | None = None
    ) -> list[dict[str, str]]:
        """Return metadata for the exact launch target or effective session bundle.

        Sources a provider could not read are reported through ``warnings``.
        Such incomplete catalogs are cached only briefly, so a retry rescans soon.
        """
        if frame.base_ref is not None and harness_account_key(frame.harness) not in {
            "codex",
            "claude",
        }:
            raise ValueError("Worktree base preview supports Claude and Codex")
        base = _base_revision(root, frame.base_ref) if frame.base_ref is not None else None
        key = (
            str(root),
            frame.harness,
            base[1] if base else None,
            frame.session_id,
            frame.agent_id,
            frame.agent_version,
            frame.sub_agent_name,
            frame.workflows_enabled,
            tuple(frame.skills_filter)
            if isinstance(frame.skills_filter, list)
            else frame.skills_filter,
        )
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0] > time.monotonic():
                self._cache.move_to_end(key)
                if warnings is not None:
                    warnings.extend(cached[2])
                return list(cached[1])
            problems: list[str] = []
            if frame.session_id is None:

                def discover_at(workspace: Path) -> list[SkillSpec]:
                    ctx = skill_source_context_from_env(
                        roots=(workspace,),
                        harness=frame.harness,
                        skills_filter=frame.skills_filter,
                        warnings=problems,
                    )
                    return resolve_harness_skills(ctx, frame.harness)

                if base is None:
                    skills = discover_at(root)
                else:
                    with _base_skill_workspace(root, *base, problems) as workspace:
                        skills = discover_at(workspace)
            else:
                response = self._fetch_bundle(frame)
                response.raise_for_status()
                if (
                    response.headers.get("X-Agent-Id") != frame.agent_id
                    or response.headers.get("X-Agent-Version") != frame.agent_version
                ):
                    raise ValueError("The session's agent changed during discovery; retry")
                # Only metadata escapes this scope; invocation reads its own bundle.
                with tempfile.TemporaryDirectory(prefix="host-skill-bundle-") as tmp:
                    directory = Path(tmp)
                    spec = load(
                        response.content,
                        dest=directory,
                        expand_env=response.headers.get("X-Agent-Session-Scoped") == "false",
                        prune_invalid_sub_agents=True,
                    )
                    # Same rule as the runner: a missing header means no memory.
                    if response.headers.get(MEMORY_HEADER) != "1":
                        spec = without_memory_tools(spec)
                    if frame.sub_agent_name:
                        spec, directory = _subagent_bundle(spec, directory, frame.sub_agent_name)
                    skills = resolve_session_skills(
                        spec,
                        (root, directory),
                        directory,
                        warnings=problems,
                        workflows_enabled=frame.workflows_enabled,
                    )
            result = [
                {"name": skill.name, "description": skill.description}
                | ({"display_name": skill.display_name} if skill.display_name else {})
                for skill in skills
            ]
            if warnings is not None:
                warnings.extend(problems)
            ttl = INCOMPLETE_CATALOG_TTL_SECONDS if problems else SKILLS_CACHE_TTL_SECONDS
            self._cache[key] = (time.monotonic() + ttl, result, problems)
            self._cache.move_to_end(key)
            while len(self._cache) > _MAX_CACHED_CATALOGS:
                self._cache.popitem(last=False)
            return list(result)
