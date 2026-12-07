"""Paste host image paths into a terminal pane.

Claude Code turns a pasted image path into an image attachment. The paste
presses no Enter, so it joins the draft already in the input box.
"""

from __future__ import annotations

import shlex
import subprocess
import unicodedata
import uuid
from collections.abc import Sequence

_PASTE_TIMEOUT_S = 5.0


def paste_image_paths(socket_path: str, tmux_target: str, paths: Sequence[str]) -> None:
    """
    Bracketed-paste the shell-quoted paths and one trailing space into a pane.

    The trailing space keeps text typed next apart from the last path.

    :param socket_path: Absolute path to the pane's tmux socket.
    :param tmux_target: tmux pane target, e.g. ``"main"``.
    :param paths: Host image paths, e.g. ``["/cache/image.png"]``.
    :raises ValueError: If no path is given, or a path is empty or holds a
        control character.
    :raises RuntimeError: If tmux fails or times out.
    """
    if not paths or any(
        not path or any(unicodedata.category(char) == "Cc" for char in path) for path in paths
    ):
        raise ValueError("Image paths must be nonempty and contain no control characters.")
    buffer_name = f"omnigent-images-{uuid.uuid4().hex}"
    try:
        subprocess.run(
            [
                "tmux",
                "-S",
                socket_path,
                "load-buffer",
                "-b",
                buffer_name,
                "-",
                ";",
                "paste-buffer",
                "-p",
                "-d",
                "-b",
                buffer_name,
                "-t",
                tmux_target,
            ],
            input=(shlex.join(paths) + " ").encode("utf-8"),
            capture_output=True,
            check=True,
            timeout=_PASTE_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not paste the images into the terminal.") from exc
