"""Helpers for Claude CLI launch args shared by the server and the runner."""

from __future__ import annotations

from collections.abc import Sequence


def interactive_claude_launch_args(args: Sequence[str]) -> list[str]:
    """Remove stored headless options when a terminal launch has no prompt.

    An explicit prompt preserves a one-shot invocation. Required option values,
    unknown options and text after ``--`` stay opaque.

    :param args: Stored Claude arguments, e.g. ``["--print", "--verbose"]``.
    :returns: Interactive arguments, e.g. ``["--verbose"]``.
    """
    required_values = {
        "--agent",
        "--agents",
        "--append-system-prompt",
        "--append-system-prompt-file",
        "--autocompact",
        "--debug-file",
        "--effort",
        "--environment",
        "--fallback-model",
        "--input-format",
        "--json-schema",
        "--max-budget-usd",
        "--max-turns",
        "--model",
        "--name",
        "-n",
        "--output-format",
        "--permission-mode",
        "--permission-prompt-tool",
        "--resume-session-at",
        "--session-id",
        "--setting-sources",
        "--settings",
        "--system-prompt",
        "--system-prompt-file",
        "--system-prompt-snapshot",
    }
    variadic_values = {
        "--add-dir",
        "--allowedTools",
        "--allowed-tools",
        "--betas",
        "--disallowedTools",
        "--disallowed-tools",
        "--file",
        "--mcp-config",
        "--plugin-dir",
        "--tools",
    }
    optional_values = {
        "--cloud",
        "--debug",
        "-d",
        "--from-pr",
        "--prompt-suggestions",
        "--remote-control",
        "--resume",
        "-r",
        "--teleport",
        "--worktree",
        "-w",
    }
    switches = {
        "--allow-dangerously-skip-permissions",
        "--ax-screen-reader",
        "--bare",
        "--brief",
        "--chrome",
        "--continue",
        "-c",
        "--dangerously-skip-permissions",
        "--desktop",
        "--disable-slash-commands",
        "--fork-session",
        "--forward-subagent-text",
        "--ide",
        "--include-hook-events",
        "--include-partial-messages",
        "--no-chrome",
        "--no-session-persistence",
        "--replay-user-messages",
        "--restricted",
        "--safe-mode",
        "--strict-mcp-config",
        "--tmux",
        "--verbose",
    }
    headless_options = {
        "--print",
        "-p",
        "--input-format",
        "--output-format",
        "--no-session-persistence",
        "--replay-user-messages",
        "--include-partial-messages",
        "--include-hook-events",
        "--forward-subagent-text",
        "--prompt-suggestions",
    }
    known_options = (
        required_values | variadic_values | optional_values | switches | headless_options
    )
    kept: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--" or not arg.startswith("-"):
            return list(args)
        option, joined, _ = arg.partition("=")
        end = index + 1
        if option in required_values | variadic_values and not joined and end < len(args):
            end += 1  # A required value may itself look like an option.
        if option in variadic_values or (option in optional_values and not joined):
            while end < len(args) and not args[end].startswith("-"):
                end += 1
                if option in optional_values:
                    break
        if option not in known_options:
            return list(args)
        if option not in headless_options:
            kept.extend(args[index:end])
        index = end
    return kept


def without_claude_session_id_arg(args: Sequence[str]) -> list[str]:
    """
    Drop a ``--session-id`` from Claude launch args.

    The id names one Claude session, so a launch that must not reuse it
    (a cold ``--resume``, or a new session continuing an old one) drops it.

    :param args: Claude args, e.g. ``["--session-id", "<uuid>", "--verbose"]``.
    :returns: *args* without ``--session-id <value>`` / ``--session-id=<value>``,
        e.g. ``["--verbose"]``.
    """
    kept: list[str] = []
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        if arg == "--session-id":
            skip_value = True
            continue
        if arg.startswith("--session-id="):
            continue
        kept.append(arg)
    return kept


# @deprecated, remove in 0.22.0 with the runner's legacy-prompt handling:
# clients before 0.20.0 stored ``-p`` in the persisted launch args.
def claude_legacy_launch_prompt(args: Sequence[str] | None) -> str | None:
    """
    Return the ``-p`` prompt older clients stored ahead of the launch flags.

    :param args: Persisted pass-through args, e.g.
        ``["hello", "--permission-mode", "auto"]``.
    :returns: The leading positional, e.g. ``"hello"``, or ``None``.
    """
    if not args or args[0].startswith("-"):
        return None
    return args[0]
