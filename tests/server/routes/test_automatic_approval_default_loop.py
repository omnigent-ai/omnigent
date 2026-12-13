"""The account automatic approval default does no blocking work on the server loop."""

from __future__ import annotations

import subprocess
import sys
import textwrap

# Runs in a fresh interpreter so no earlier test has already imported the bridges.
_COLD_PROCESS_CHECK = textwrap.dedent(
    """
    import asyncio
    import sys
    import threading
    from types import SimpleNamespace

    import omnigent.server.app  # loaded before the server handles a request
    from omnigent.server.routes._sessions.orchestration import (
        _automatic_approval_launch_args,
    )
    from omnigent.server.schemas import SessionCreateRequest

    BRIDGES = (
        "omnigent.harnesses.claude_native.bridge",
        "omnigent.harnesses.codex_native.bridge",
    )
    assert not [name for name in BRIDGES if name in sys.modules]

    loop_events = []
    watching = threading.Event()
    loop_thread = threading.get_ident()

    def record(event, args):
        if not watching.is_set() or threading.get_ident() != loop_thread:
            return
        if event in {"import", "open"} or event.startswith("os."):
            loop_events.append((event, str(args[0]) if args else ""))

    sys.addaudithook(record)

    async def main():
        # Start the default executor, which the saved-setting read runs on.
        await asyncio.to_thread(lambda: None)
        # Without settings storage the saved setting reads as off.
        conversation_store = SimpleNamespace(storage_location=None)
        cases = [
            ({}, False),
            ({}, True),
            ({}, None),
            ({"omnigent.claude_native.bridge_id": "bridge_a"}, None),
            ({"omnigent.codex_native.bridge_id": "bridge_b"}, None),
        ]
        for labels, automatic_approval in cases:
            body = SessionCreateRequest(
                agent_id="agent_a", labels=labels, automatic_approval=automatic_approval
            )
            for harness in ("claude-native", "codex-native"):
                watching.set()
                try:
                    await _automatic_approval_launch_args(
                        body,
                        agent=SimpleNamespace(name="agent_a"),
                        selected_harness=harness,
                        spec=None,
                        conversation_store=conversation_store,
                        user_id=None,
                    )
                finally:
                    watching.clear()

    asyncio.run(main())
    assert not loop_events, loop_events
    assert not [name for name in BRIDGES if name in sys.modules]
    """
)


def test_automatic_approval_default_does_no_filesystem_work_on_the_loop() -> None:
    """Resolving the default imports nothing and touches no files on the loop's thread."""
    result = subprocess.run(
        [sys.executable, "-c", _COLD_PROCESS_CHECK],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
