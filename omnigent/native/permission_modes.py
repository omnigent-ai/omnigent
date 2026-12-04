"""Native permission modes accepted by automations and their launch arguments."""

# Keep these mappings aligned with the web permission constants in
# claudePermissionMode.ts and nativeHarnessModes.ts.
PERMISSION_LAUNCH_ARGS: dict[str, dict[str, list[str]]] = {
    "claude-native": {
        "default": ["--permission-mode", "default"],
        "auto": ["--permission-mode", "auto"],
        "acceptEdits": ["--permission-mode", "acceptEdits"],
        "plan": ["--permission-mode", "plan"],
        "dontAsk": ["--permission-mode", "dontAsk"],
        "bypassPermissions": ["--permission-mode", "bypassPermissions"],
    },
    "codex-native": {
        "default": [],
        "ask-for-approval": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="user"',
        ],
        "approve-for-me": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="auto_review"',
        ],
        "full-access": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
        "read-only": ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
        "bypass": [],
    },
    "cursor-native": {
        "default": [],
        "auto-review": ["--auto-review"],
        "plan": ["--mode", "plan"],
        "ask": ["--mode", "ask"],
        "yolo": ["--yolo"],
    },
    "antigravity-native": {"default": [], "skip": ["--dangerously-skip-permissions"]},
    "devin-native": {
        "normal": [],
        "accept-edits": ["--permission-mode", "accept-edits"],
        "smart": ["--permission-mode", "smart"],
        "dangerous": ["--permission-mode", "dangerous"],
    },
}

# Shared by every rejection of an automation's permission_mode.
AGENT_DEFAULT_PERMISSION_MODE_HINT = "JSON null (not the string 'null') for the agent default"

# Modes that skip the approval prompt (``dontAsk`` denies instead, by rules the server
# cannot see). An automation runs in one only when the task itself selects it, never
# through an agent default or a reused session's live mode.
APPROVAL_SKIPPING_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        "bypassPermissions",  # claude-native, claude-sdk, acp
        "dontAsk",  # claude-native
        "full-access",  # codex-native
        "bypass",  # codex-native
        "yolo",  # cursor-native
        "skip",  # antigravity-native
        "dangerous",  # devin-native
    }
)


# Launch flags that start a native CLI without an approval gate. Codex's full bypass is
# what spec-derived args emit for ``yolo``.
APPROVAL_SKIPPING_LAUNCH_ARGS: tuple[tuple[str, ...], ...] = (
    *(
        tuple(args)
        for modes in PERMISSION_LAUNCH_ARGS.values()
        for mode, args in modes.items()
        if mode in APPROVAL_SKIPPING_PERMISSION_MODES and args
    ),
    ("--dangerously-skip-permissions",),
    ("--dangerously-bypass-approvals-and-sandbox",),
    ("--ask-for-approval", "never"),
)


def approval_skipping_launch_flag(launch_args: list[str] | tuple[str, ...]) -> str | None:
    """The first flag in *launch_args* that starts a native CLI without an approval gate.

    :param launch_args: A session's CLI args, e.g. ``["--permission-mode", "auto"]``.
    :returns: The matched flag, e.g. ``"--dangerously-skip-permissions"``, or ``None``.
    """
    args = list(launch_args)
    for needle in APPROVAL_SKIPPING_LAUNCH_ARGS:
        width = len(needle)
        if any(tuple(args[i : i + width]) == needle for i in range(len(args) - width + 1)):
            return " ".join(needle)
    return None


def launch_args_skip_approval(launch_args: list[str] | tuple[str, ...]) -> bool:
    """Whether *launch_args* start a native CLI without an approval gate."""
    return approval_skipping_launch_flag(launch_args) is not None


# Modes in which a person approves what the harness asks about before it runs. Every
# other mode, an unknown one included, may act with no person in the loop: it skips
# approval, lets a classifier or reviewer approve, or runs some actions unasked.
PERSON_APPROVAL_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        "default",  # claude-native, codex-native, cursor-native, antigravity-native
        "plan",  # claude-native, cursor-native
        "ask-for-approval",  # codex-native
        "read-only",  # codex-native
        "ask",  # cursor-native
        "normal",  # devin-native
    }
)


# Each harness's auto mode: actions run without a prompt, but a classifier or reviewer
# still checks them, so it isn't a mode that skips approval. Lead, role and
# agent-started sessions start in it when nothing chose a mode.
AUTO_PERMISSION_MODES: dict[str, str] = {
    "claude-native": "auto",
    "codex-native": "approve-for-me",
}


def auto_mode_launch_args(harness: str | None) -> list[str] | None:
    """The launch args that start *harness* in its auto mode.

    :param harness: A canonical harness, e.g. ``"codex-native"``.
    :returns: The CLI args, or ``None`` when the harness has no auto mode.
    """
    mode = AUTO_PERMISSION_MODES.get(harness or "")
    return None if mode is None else list(PERMISSION_LAUNCH_ARGS[harness or ""][mode])


# Modes an agent's owner can pick in the agent editor as its sessions' default. Codex's
# ``bypass`` rides a conversation label rather than launch args, so it isn't offered.
AGENT_DEFAULT_PERMISSION_MODES: dict[str, tuple[str, ...]] = {
    "claude-native": tuple(PERMISSION_LAUNCH_ARGS["claude-native"]),
    "codex-native": tuple(
        mode for mode in PERMISSION_LAUNCH_ARGS["codex-native"] if mode != "bypass"
    ),
}


def created_session_launch_args(harness: str | None, mode: str) -> list[str] | None:
    """
    Launch args for a session created with ``permission_mode``, e.g. by ``sys_session_create``.

    The creating agent chooses the mode, and what it reads (a ticket, a message)
    can try to steer that choice, so a mode that skips approval is refused: the
    new session keeps an approval prompt or the harness's own reviewer.

    :param harness: The new session's canonical harness, e.g. ``"codex-native"``.
    :param mode: A mode in that harness's vocabulary, e.g. ``"approve-for-me"``.
    :returns: The CLI args, or ``None`` when the mode is the harness's own default.
    :raises ValueError: The mode skips approval, or the harness doesn't offer it.
    """
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise ValueError(
            f"permission_mode {mode!r} skips approval, which a created session can't use; "
            "choose a mode that asks for approval or uses the harness's reviewer"
        )
    modes = PERMISSION_LAUNCH_ARGS.get(harness or "", {})
    if mode not in modes:
        choices = [name for name in modes if name not in APPROVAL_SKIPPING_PERMISSION_MODES]
        supported = f"use one of {', '.join(map(repr, choices))}" if choices else "omit it"
        raise ValueError(
            f"permission_mode {mode!r} is not a mode of {harness or 'this agent'!r}; {supported}"
        )
    return list(modes[mode]) or None


# The shared meaning of each mode across harness vocabularies. Keep aligned with
# ``PERMISSION_MODE_CONCEPTS`` in nativeHarnessModes.ts, which draws the mode icons.
PERMISSION_MODE_CONCEPTS: dict[str, dict[str, str]] = {
    "claude-native": {
        "default": "manual",
        "auto": "automatic",
        "acceptEdits": "edit-automatic",
        "plan": "read-only",
        "dontAsk": "deny",
        "bypassPermissions": "full-access",
    },
    "codex-native": {
        "default": "manual",
        "ask-for-approval": "manual",
        "approve-for-me": "automatic",
        "full-access": "full-access",
        "read-only": "read-only",
        "bypass": "full-access",
    },
    "cursor-native": {
        "default": "manual",
        "auto-review": "automatic",
        "plan": "read-only",
        "ask": "read-only",
        "yolo": "full-access",
    },
    "antigravity-native": {"default": "manual", "skip": "full-access"},
}

# A child spawned to do work inherits these. A planning or read-only parent's
# child would stop to ask before its first edit, so those modes stay with the parent.
_INHERITED_PERMISSION_CONCEPTS: frozenset[str] = frozenset(
    {"manual", "automatic", "edit-automatic"}
)


def inherited_permission_mode(
    parent_harness: str, parent_mode: str, child_harness: str | None
) -> str | None:
    """
    The mode a sub-agent inherits from its parent's live permission mode.

    The same harness keeps the parent's mode. Another harness gets its one mode
    with the same concept, e.g. Claude Code ``auto`` becomes Codex ``approve-for-me``.
    Approval-skipping, planning and read-only modes, and a parent's harness
    default, aren't inherited.

    :param parent_harness: The parent's canonical harness, e.g. ``"claude-native"``.
    :param parent_mode: The parent's current mode in that harness, e.g. ``"auto"``.
    :param child_harness: The child's canonical harness, e.g. ``"codex-native"``.
    :returns: A mode in the child's vocabulary, or ``None`` to keep its default.
    """
    if parent_mode == "default" or parent_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return None
    concept = PERMISSION_MODE_CONCEPTS.get(parent_harness, {}).get(parent_mode)
    if concept not in _INHERITED_PERMISSION_CONCEPTS:
        return None
    if child_harness == parent_harness:
        return parent_mode
    matches = [
        mode
        for mode, mode_concept in PERMISSION_MODE_CONCEPTS.get(child_harness or "", {}).items()
        if mode_concept == concept and mode != "default"
    ]
    return matches[0] if len(matches) == 1 else None
