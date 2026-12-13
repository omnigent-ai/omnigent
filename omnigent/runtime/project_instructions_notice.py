"""Compose project instruction updates for Claude's hidden runtime context."""

import logging
from pathlib import Path

#: Runner hello capability: the runner saves project-instruction updates for its sessions.
CAP_PROJECT_INSTRUCTION_REFRESH = "project_instruction_refresh"

_logger = logging.getLogger(__name__)
PROJECT_INSTRUCTIONS_UPDATED_NOTICE = (
    "Omnigent: this session's project instructions changed after it launched. "
    "The current versions below replace the earlier mandate, role charter or persona, "
    "and related guidance. Follow them from now on.\n\n"
)
PROJECT_INSTRUCTIONS_REMOVED_NOTICE = (
    PROJECT_INSTRUCTIONS_UPDATED_NOTICE + "The project instructions have been removed."
)
PROJECT_INSTRUCTIONS_SESSION_START_NOTICE = (
    "Omnigent: this session's project instructions changed after it launched. The current "
    "versions below replace the matching mandate, role charter or persona, and related "
    "guidance in your system prompt and launch context; the rest still applies. Follow "
    "them from now on. If this is a saved-output preview, read the whole saved file now.\n\n"
)


def deliver_claude_instructions_update(bridge_dir: Path, update: str) -> None:
    """Send one hidden prompt update and retain the latest version for SessionStart."""
    from omnigent.harnesses.claude_native.bridge import (
        write_instructions_update,
        write_startup_instructions_update,
    )

    write_instructions_update(bridge_dir, update)
    startup = PROJECT_INSTRUCTIONS_SESSION_START_NOTICE + update.removeprefix(
        PROJECT_INSTRUCTIONS_UPDATED_NOTICE
    )
    try:
        write_startup_instructions_update(bridge_dir, startup)
    except OSError:
        _logger.warning(
            "Could not retain changed project instructions for SessionStart.", exc_info=True
        )
