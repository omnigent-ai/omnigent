"""Host-owned menu discovery for directories and session agent bundles."""

from __future__ import annotations

import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

import httpx

from omnigent.automations_availability import AUTOMATIONS_HEADER, without_scheduled_task_tools
from omnigent.host.frames import SKILL_KIND_COMMAND, HostSkillsFrame
from omnigent.memory_availability import MEMORY_HEADER, without_memory_tools
from omnigent.spec import load
from omnigent.spec.skill_sources import (
    harness_passthrough_commands,
    resolve_harness_skills,
    resolve_session_skills,
    session_passthrough_commands,
    skill_source_context_from_env,
)
from omnigent.spec.types import AgentSpec, SkillSpec

SKILLS_CACHE_TTL_SECONDS = 60.0
# Incomplete catalogs stay cached just long enough to absorb bursts of requests
# while a source keeps failing, and short enough that Retry rescans soon.
INCOMPLETE_CATALOG_TTL_SECONDS = 5.0
_MAX_CACHED_CATALOGS = 128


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
        key = (
            str(root),
            frame.harness,
            frame.session_id,
            frame.agent_id,
            frame.agent_version,
            frame.sub_agent_name,
            frame.workflows_enabled,
            frame.session_triggers_enabled,
            tuple(sorted(frame.session_skills)),
            tuple(frame.skills_filter)
            if isinstance(frame.skills_filter, list)
            else frame.skills_filter,
            frame.passthrough_commands,
        )
        self._lock.acquire()
        locked = True
        try:
            cached = self._cache.get(key)
            if cached is not None and cached[0] > time.monotonic():
                self._cache.move_to_end(key)
                if warnings is not None:
                    warnings.extend(cached[2])
                return list(cached[1])
            problems: list[str] = []
            commands: list[SkillSpec] = []
            if frame.session_id is None:
                ctx = skill_source_context_from_env(
                    roots=(root,),
                    harness=frame.harness,
                    skills_filter=frame.skills_filter,
                    warnings=problems,
                )
                skills = resolve_harness_skills(ctx, frame.harness)
                if frame.passthrough_commands:
                    commands = harness_passthrough_commands(ctx, frame.harness)
            else:
                # The read can wait out a rate limit, so other discoveries don't wait on
                # it, and a failed read reports without waiting for them.
                self._lock.release()
                locked = False
                response = self._fetch_bundle(frame)
                response.raise_for_status()
                self._lock.acquire()
                locked = True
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
                    # Same rule as the runner: a missing header means no memory, and
                    # X-Omnigent-Automations: 0 turns off scheduled-task tools & skills.
                    if response.headers.get(MEMORY_HEADER) != "1":
                        spec = without_memory_tools(spec)
                    if response.headers.get(AUTOMATIONS_HEADER) == "0":
                        spec = without_scheduled_task_tools(spec)
                    if frame.sub_agent_name:
                        spec, directory = _subagent_bundle(spec, directory, frame.sub_agent_name)
                    skills = resolve_session_skills(
                        spec,
                        (root, directory),
                        directory,
                        warnings=problems,
                        workflows_enabled=frame.workflows_enabled,
                        session_triggers_enabled=frame.session_triggers_enabled,
                        session_skills=frozenset(frame.session_skills),
                    )
                    if frame.passthrough_commands:
                        commands = session_passthrough_commands(
                            spec, (root, directory), directory, warnings=problems
                        )
            result = [
                {"name": skill.name, "description": skill.description}
                | ({"display_name": skill.display_name} if skill.display_name else {})
                for skill in skills
            ]
            # A skill, then a personal command, wins a name, as in Claude Code.
            listed = {skill.name for skill in skills}
            for command in commands:
                if command.name not in listed:
                    listed.add(command.name)
                    result.append(
                        {
                            "name": command.name,
                            "description": command.description,
                            "kind": SKILL_KIND_COMMAND,
                        }
                    )
            if warnings is not None:
                warnings.extend(problems)
            ttl = INCOMPLETE_CATALOG_TTL_SECONDS if problems else SKILLS_CACHE_TTL_SECONDS
            self._cache[key] = (time.monotonic() + ttl, result, problems)
            self._cache.move_to_end(key)
            while len(self._cache) > _MAX_CACHED_CATALOGS:
                self._cache.popitem(last=False)
            return list(result)
        finally:
            if locked:
                self._lock.release()
