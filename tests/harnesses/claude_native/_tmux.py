"""Shared tmux command handling for Claude terminal fakes."""


def _tmux_input_command(cmd: list[str]) -> list[str]:
    """Let the fake pane see the keystroke or paste before tmux updates its options."""
    if cmd[-5:] == [";", "set-option", "-gF", "@other_writes", "#{e|-:#{@other_writes},1}"]:
        cmd = cmd[:-5]
    if cmd[-4:] == [";", "set-option", "-gu", "@submitted_entry"]:
        cmd = cmd[:-4]
    return cmd
