"""
Whole-input extra for native approval prompts that are not shell calls.

``content_preview`` stops at 1024 characters. A shell call carries the ``shell_command`` extra
from :mod:`omnigent.policies.shell_approval`; any other call carries its whole input as
``tool_input``, within the same bound. A call past the bound is refused rather than shown cut,
since an approval must never cover text the person could not see.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from omnigent.policies.shell_approval import SHELL_COMMAND_MAX_CHARS

TOOL_INPUT_APPROVAL_PARAM = "tool_input"
# Bounds the event size; a gated call with longer input is refused, not shown cut.
TOOL_INPUT_MAX_CHARS = SHELL_COMMAND_MAX_CHARS
TOOL_CALL_TOO_LONG_TO_REVIEW_MESSAGE = (
    "This tool call needs approval but its input is too long to show in full on the "
    "approval card, so it was not run; retry with shorter input"
)


def tool_input_fits_approval(tool_input: Mapping[str, Any]) -> bool:
    """
    Whether a gated call's whole input is short enough to send on its approval.

    :param tool_input: The call's input, e.g. ``{"file_path": "/repo/a.py"}``.
    :returns: ``False`` when its JSON form is longer than :data:`TOOL_INPUT_MAX_CHARS`.
    """
    try:
        encoded = json.dumps(tool_input, ensure_ascii=False, default=str)
    except ValueError:  # e.g. a circular structure from a non-JSON caller
        return False
    return len(encoded) <= TOOL_INPUT_MAX_CHARS
