"""Discover fixture-owned Claude SDK CLI processes for explicit lifecycle faults."""

from __future__ import annotations

import psutil


def claude_sdk_cli_processes(
    runner_pid: int, *, model: str, agent_name: str | None = None
) -> dict[int, psutil.Process]:
    """Scope CLI discovery to a runner and model, with an optional agent marker.

    Contained CLIs remove the agent environment marker; their caller must use a
    unique model. Callers retain launch-ambiguity checks and fault injection.
    """
    try:
        descendants = psutil.Process(runner_pid).children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return {}
    processes = {}
    for process in descendants:
        try:
            name = (process.name() or "").lower()
            arguments = process.cmdline() or []
            try:
                selected_model = arguments[arguments.index("--model") + 1]
            except (ValueError, IndexError):
                continue
            command = " ".join(arguments)
            if selected_model != model or "stream-json" not in command:
                continue
            if name != "claude" and "/claude" not in command.lower():
                continue
            if (
                agent_name is not None
                and process.environ().get("HARNESS_CLAUDE_SDK_AGENT_NAME") != agent_name
            ):
                continue
            processes[process.pid] = process
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return processes
