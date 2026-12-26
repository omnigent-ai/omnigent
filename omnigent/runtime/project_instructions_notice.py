"""Compose project instruction updates for Claude's hidden runtime context."""

from pathlib import Path

#: Runner hello capability: the runner saves project-instruction updates for its sessions.
CAP_PROJECT_INSTRUCTION_REFRESH = "project_instruction_refresh"

SAVED_OUTPUT_PREVIEW_NOTICE = "If this is a saved-output preview, read the whole saved file now."
_PRESERVED_CONTEXT_NOTICE = "in your system prompt and launch context; the rest still applies. "
_SAVED_OUTPUT_PREVIEW_SUFFIX = SAVED_OUTPUT_PREVIEW_NOTICE + "\n\n"
PROJECT_INSTRUCTIONS_UPDATED_NOTICE = (
    "Omnigent: this session's guidance changed after it launched. "
    "The current text below replaces only the matching guidance Omnigent supplied earlier "
    + _PRESERVED_CONTEXT_NOTICE
    + "Follow it from now on. "
    + _SAVED_OUTPUT_PREVIEW_SUFFIX
)
PROJECT_INSTRUCTIONS_REMOVED_NOTICE = (
    "Omnigent: the guidance Omnigent supplied earlier, at launch or in a later notice, "
    "no longer applies. The rest of your system prompt and launch context still applies. "
    + _SAVED_OUTPUT_PREVIEW_SUFFIX
)
PROJECT_INSTRUCTIONS_SESSION_START_NOTICE = (
    "Omnigent: this session's project instructions changed after it launched. The current "
    "versions below replace the matching mandate, role charter or persona, and related "
    "guidance "
    + _PRESERVED_CONTEXT_NOTICE
    + "Follow them from now on. "
    + _SAVED_OUTPUT_PREVIEW_SUFFIX
)


def compose_project_instructions_update(text: str | None) -> str:
    """Describe the current guidance or its explicit removal."""
    return (
        PROJECT_INSTRUCTIONS_UPDATED_NOTICE + text if text else PROJECT_INSTRUCTIONS_REMOVED_NOTICE
    )


def deliver_claude_instructions_update(bridge_dir: Path, text: str | None) -> None:
    """Reconcile hidden prompt guidance and retain the current version for SessionStart."""
    from omnigent.harnesses.claude_native.bridge import (
        write_instructions_update,
        write_startup_instructions_update,
    )

    update = compose_project_instructions_update(text)
    write_instructions_update(bridge_dir, update)
    startup = (
        PROJECT_INSTRUCTIONS_SESSION_START_NOTICE + text
        if text
        else PROJECT_INSTRUCTIONS_REMOVED_NOTICE
    )
    # A failure here propagates, so delivery stays pending and the next turn retries.
    write_startup_instructions_update(bridge_dir, startup)
