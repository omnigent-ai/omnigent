"""Native permission modes accepted by automations and their launch arguments."""

from collections.abc import Collection, Mapping, Sequence

CLAUDE_PREAPPROVED_MODES = ("auto", "bypassPermissions")


def claude_sdk_permission_mode(env: Mapping[str, str]) -> str:
    """The mode the SDK worker reads at startup, including an inherited host setting."""
    return env.get("HARNESS_CLAUDE_SDK_PERMISSION_MODE", "auto")


# Any explicit agent choice, including yolo: false, suppresses automatic defaults.
SPEC_PERMISSION_MODE_KEYS = ("permission_mode", "yolo", "exec_mode")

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
    # Genie is headless: the runner reads this token and starts Genie's thread with the
    # matching sandbox and approval settings (see genie_session_permission_mode).
    "genie": {
        "full-access": ["--genie-permission-mode", "full-access"],
        "ask-for-approval": ["--genie-permission-mode", "ask-for-approval"],
        "approve-for-me": ["--genie-permission-mode", "approve-for-me"],
    },
    "devin-native": {
        "normal": [],
        "accept-edits": ["--permission-mode", "accept-edits"],
        "smart": ["--permission-mode", "smart"],
        "dangerous": ["--permission-mode", "dangerous"],
    },
    # Omnigent's Pi extension registers this flag. In it the server asks before
    # terminal commands, new sessions, filing on another board, and Pi's own tools but
    # reads; other tools follow Omnigent policy. Without it, Pi never asks.
    "pi-native": {"ask": ["--omnigent-approval=ask"]},
}

# ACP harnesses keep the session's mode in a conversation label rather than CLI args.
# Keep ACP_PERMISSION_MODES aligned with the web's ACP mode table in nativeHarnessModes.ts.
ACP_PERMISSION_MODES: dict[str, tuple[str, ...]] = {
    "antigravity-acp": ("default", "acceptEdits", "plan", "bypassPermissions"),
}
ACP_PERMISSION_MODE_LABEL_KEY = "omnigent.acp.permission_mode"
# Turn fields earlier runners read the ACP mode from; the server strips them from client
# event data. Runners now read it only from the session-init snapshot.
ACP_PERMISSION_MODE_TURN_KEYS = ("acp_permission_mode", "session_acp_permission_mode")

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


def created_session_launch_args(
    harness: str | None, mode: str, *, person_top_level: bool = False
) -> list[str] | None:
    """
    Launch args for a session created with ``permission_mode``, e.g. by ``sys_session_create``.

    The creating agent chooses the mode, and what it reads (a ticket, a message)
    can try to steer that choice, so a mode that skips approval is refused: the
    new session keeps an approval prompt or the harness's own reviewer.

    :param harness: The new session's canonical harness, e.g. ``"codex-native"``.
    :param mode: A mode in that harness's vocabulary, e.g. ``"approve-for-me"``.
    :param person_top_level: A person creates this top-level session in person, e.g. from
        New Chat. An ACP harness may then skip approval, as a native CLI may through its
        ``terminal_launch_args``.
    :returns: The CLI args, or ``None`` when the mode is the harness's own default.
    :raises ValueError: The mode skips approval, or the harness doesn't offer it.
    """
    person_acp_create = person_top_level and harness in ACP_PERMISSION_MODES
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES and not person_acp_create:
        raise ValueError(
            f"permission_mode {mode!r} skips approval, which a created session can't use; "
            "choose a mode that asks for approval or uses the harness's reviewer"
        )
    modes = _permission_mode_args(harness)
    if mode not in modes:
        choices = [name for name in modes if name not in APPROVAL_SKIPPING_PERMISSION_MODES]
        supported = f"use one of {', '.join(map(repr, choices))}" if choices else "omit it"
        raise ValueError(
            f"permission_mode {mode!r} is not a mode of {harness or 'this agent'!r}; {supported}"
        )
    return list(modes[mode]) or None


def _permission_mode_args(harness: str | None) -> dict[str, list[str]]:
    """The modes a harness takes at create time, each with its CLI args (empty for ACP)."""
    if harness in ACP_PERMISSION_MODES:
        return {name: [] for name in ACP_PERMISSION_MODES[harness]}
    return PERMISSION_LAUNCH_ARGS.get(harness or "", {})


def acp_permission_init_mode(
    labels: Mapping[str, str] | None, harness_override: str | None
) -> str | None:
    """
    The session's ACP permission mode for its runner init snapshot, from the server's label.

    The runner checks it again against the harness it spawns, which for a session on its
    agent's own harness only the runner resolves.

    :param labels: The session's labels, e.g. ``{"omnigent.acp.permission_mode": "plan"}``.
    :param harness_override: The session's harness override, e.g. ``"antigravity-acp"``.
    :returns: The mode, or ``None`` when unset or not offered by the override's harness
        (by any ACP harness when there is no override).
    """
    mode = (labels or {}).get(ACP_PERMISSION_MODE_LABEL_KEY)
    if harness_override is not None:
        offered = ACP_PERMISSION_MODES.get(harness_override, ())
    else:
        offered = tuple(m for modes in ACP_PERMISSION_MODES.values() for m in modes)
    return mode if mode in offered else None


def without_codex_permission_args(
    args: Sequence[str] | None,
    *,
    required_value_options: Collection[str] = (),
    stop_at_separator: bool = False,
) -> list[str]:
    """
    Drop supported separated, equals-joined, and standalone Codex permission selectors.

    :param args: Launch args, e.g. ``["--sandbox", "workspace-write", "--verbose"]``.
    :param required_value_options: Other options that own their next argument, even if it
        looks like an option.
    :param stop_at_separator: Preserve an unowned ``--`` and all arguments after it.
    :returns: The other args in order, e.g. ``["--verbose"]``.
    """
    config_keys = {
        "approval_policy",
        "approvals_reviewer",
        "default_permissions",
        "sandbox_mode",
    }
    value_options = {"--ask-for-approval", "-a", "--sandbox", "-s"}
    kept: list[str] = []
    args = list(args or ())
    index = 0
    while index < len(args):
        arg = args[index]
        if stop_at_separator and arg == "--":
            kept.extend(args[index:])
            break
        if arg in required_value_options:
            kept.extend(args[index : index + 2])
            index += 2
            continue
        # A following option is never a value; e.g. a bare ``-c`` is Claude's ``--continue``.
        has_value = index + 1 < len(args) and not args[index + 1].startswith("-")
        if arg == "--dangerously-bypass-approvals-and-sandbox":
            index += 1
            continue
        if arg in value_options:
            index += 2 if has_value else 1
            continue
        if arg.startswith(("--ask-for-approval=", "-a=", "--sandbox=", "-s=")):
            index += 1
            continue
        if arg in {"--config", "-c"} and has_value:
            key, separator, _ = args[index + 1].partition("=")
            if separator and key.strip() in config_keys:
                index += 2
                continue
            kept.extend(args[index : index + 2])
            index += 2
            continue
        if arg.startswith(("--config=", "-c=")):
            key, separator, _ = arg.split("=", 1)[1].partition("=")
            if separator and key.strip() in config_keys:
                index += 1
                continue
        kept.append(arg)
        index += 1
    return kept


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
    "genie": {
        "ask-for-approval": "manual",
        "approve-for-me": "automatic",
        "full-access": "full-access",
    },
    "antigravity-acp": {
        "default": "manual",
        "acceptEdits": "edit-automatic",
        "plan": "read-only",
        "bypassPermissions": "full-access",
    },
}

GENIE_PERMISSION_MODE_FLAG = "--genie-permission-mode"
# The spawn-env key the runner sets and the Genie harness reads.
GENIE_PERMISSION_MODE_ENV = "HARNESS_GENIE_PERMISSION_MODE"
# The mode of a Genie session whose launch args name none: one created before Genie
# had modes, or by a client that sends none. Genie ran with full access then.
GENIE_UNFLAGGED_PERMISSION_MODE = "full-access"
# The mode for a flag whose value Omnigent doesn't know, so a bad value never widens access.
GENIE_UNKNOWN_PERMISSION_MODE = "ask-for-approval"


def genie_permission_mode_from_launch_args(args: Sequence[str] | None) -> str | None:
    """
    Read the Genie permission mode a session's launch args name.

    The last ``--genie-permission-mode`` (or ``--genie-permission-mode=<mode>``) before
    the ``--`` prompt separator wins. A last flag with a missing or unknown value names
    :data:`GENIE_UNKNOWN_PERMISSION_MODE`, not an earlier valid mode.

    :param args: The session's ``terminal_launch_args``, e.g.
        ``["--genie-permission-mode", "ask-for-approval"]``.
    :returns: A mode from ``PERMISSION_LAUNCH_ARGS["genie"]``, or ``None`` when no flag
        is present.
    """
    options = list(args or ())
    if "--" in options:
        options = options[: options.index("--")]
    value: str | None = None
    found = False
    for index, arg in enumerate(options):
        if arg == GENIE_PERMISSION_MODE_FLAG:
            found = True
            value = options[index + 1] if index + 1 < len(options) else None
        elif arg.startswith(GENIE_PERMISSION_MODE_FLAG + "="):
            found = True
            value = arg.partition("=")[2]
    if not found:
        return None
    return value if value in PERMISSION_LAUNCH_ARGS["genie"] else GENIE_UNKNOWN_PERMISSION_MODE


def genie_agent_created_launch_args(args: Sequence[str] | None) -> list[str]:
    """
    Launch args for a Genie session an agent or automation starts.

    Only a person picks the unflagged mode (full access), so args that name no mode get
    Ask for approval, ahead of any ``--`` prompt text.

    :param args: The args chosen so far, e.g. ``None`` or an inherited mode's args.
    :returns: Args that name a Genie mode.
    """
    options = list(args or ())
    if genie_permission_mode_from_launch_args(options) is not None:
        return options
    cut = options.index("--") if "--" in options else len(options)
    ask = PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"]
    return [*options[:cut], *ask, *options[cut:]]


def genie_session_permission_mode(args: Sequence[str] | None) -> str:
    """
    The mode a Genie session with these launch args runs in.

    :param args: The session's ``terminal_launch_args``.
    :returns: The named mode, or :data:`GENIE_UNFLAGGED_PERMISSION_MODE` when none is named.
    """
    return genie_permission_mode_from_launch_args(args) or GENIE_UNFLAGGED_PERMISSION_MODE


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


# Each harness's automatic-review mode: a reviewer, not a person, answers approval
# prompts, and a risky action is still refused.
AUTOMATIC_REVIEW_PERMISSION_MODES: dict[str, str] = {
    "claude-native": "auto",
    "codex-native": "approve-for-me",
    "cursor-native": "auto-review",
    "devin-native": "smart",
}


def automatic_review_launch_args(harness: str | None) -> list[str] | None:
    """
    Launch args that start *harness* in its automatic-review mode.

    :param harness: The new session's canonical harness, e.g. ``"codex-native"``.
    :returns: The CLI args, or ``None`` when the harness has no such mode, so it
        keeps its own default rather than any mode that skips approval.
    """
    mode = AUTOMATIC_REVIEW_PERMISSION_MODES.get(harness or "")
    if mode is None:
        return None
    return created_session_launch_args(harness, mode)


# Each harness's explicit manual mode: a person answers every approval prompt. It is
# named on the command line because launching without a flag takes the CLI's own
# default, which the user's CLI settings may point at an automatic reviewer. Codex's
# is Ask for approval: Approve for me's sandbox, with a person as the reviewer. Cursor
# and Devin have no flag for their prompting default, so they keep it.
MANUAL_REVIEW_PERMISSION_MODES: dict[str, str] = {
    "claude-native": "default",
    "codex-native": "ask-for-approval",
}


def manual_review_launch_args(harness: str | None) -> list[str] | None:
    """
    Launch args that start *harness* in its explicit manual mode.

    :param harness: The new session's canonical harness, e.g. ``"claude-native"``.
    :returns: The CLI args, or ``None`` when the harness has no flag for it.
    """
    mode = MANUAL_REVIEW_PERMISSION_MODES.get(harness or "")
    if mode is None:
        return None
    return created_session_launch_args(harness, mode)
