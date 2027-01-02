#!/usr/bin/env python3
"""Validate the Muse MSP harness against a real local ``muse serve`` binary."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from omnigent.harnesses.muse_native.bridge import inject_user_message
from omnigent.inner.muse.msp_transport import MspTransport
from omnigent.inner.muse.muse_executor import (
    MuseTextDelta,
    MuseTextInput,
    MuseTransportError,
    MuseTurnFinished,
)

_FAILURES: list[str] = []


def report(name: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}: {name} — {detail}")
    if not ok:
        _FAILURES.append(name)


async def echo_turn(transport: MspTransport, session_id: str, text: str) -> tuple[str, object]:
    events = [
        event
        async for event in transport.run_turn(
            session_id,
            parts=[MuseTextInput(text)],
            reasoning_effort=None,
        )
    ]
    body = "".join(event.text for event in events if isinstance(event, MuseTextDelta))
    return body, events[-1] if events else None


async def run_validation(muse_bin: str) -> None:
    with tempfile.TemporaryDirectory() as cwd:
        transport = await MspTransport.spawn(executable=muse_bin, cwd=cwd, provider="echo")
        try:
            session_id = await transport.start_session(
                workspace_root=cwd,
                model=None,
                approval_mode="onRequest",
            )

            marker = "muse-validation-positive"
            body, final = await echo_turn(transport, session_id, marker)
            report(
                "positive echo turn",
                isinstance(final, MuseTurnFinished)
                and final.state == "completed"
                and marker in body,
                f"terminal={getattr(final, 'state', None)!r}, echo={body[:120]!r}",
            )

            models = await transport._client.request("model/list", {"sessionId": session_id})
            rows = models.get("models", []) if isinstance(models, dict) else []
            model_id = rows[0].get("modelId") if rows and isinstance(rows[0], dict) else None
            if not isinstance(model_id, str) or not model_id:
                report("structured setModel wire shape", False, "model/list returned no model id")
            else:
                try:
                    await transport.set_model(session_id, model_id)
                except MuseTransportError as exc:
                    detail = str(exc)
                    wire_decoded = "invalid type" not in detail.lower() and (
                        "invalidparams" not in detail.lower()
                        and "invalid params" not in detail.lower()
                    )
                    report(
                        "structured setModel wire shape",
                        wire_decoded,
                        "host decoded the model object and rejected the echo-runtime target: "
                        f"{detail[:160]}",
                    )
                else:
                    report(
                        "structured setModel wire shape",
                        True,
                        f"host accepted model {model_id!r}",
                    )

            try:
                events = transport.run_turn(
                    session_id,
                    parts=[MuseTextInput("reject this effort")],
                    reasoning_effort="ludicrous",
                )
                async for _ in events:
                    pass
            except MuseTransportError as exc:
                detail = str(exc)
                report(
                    "negative invalid reasoning effort",
                    "invalid" in detail.lower(),
                    f"rejected as {detail[:160]}",
                )
            else:
                report(
                    "negative invalid reasoning effort",
                    False,
                    "host accepted an effort outside the closed MSP enum",
                )

            marker = "muse-validation-after-rejection"
            body, final = await echo_turn(transport, session_id, marker)
            report(
                "session survives rejected input",
                isinstance(final, MuseTurnFinished)
                and final.state == "completed"
                and marker in body,
                f"terminal={getattr(final, 'state', None)!r}, echo={body[:120]!r}",
            )
        finally:
            await transport.close()


def tmux_capture(env: dict[str, str], socket_name: str, target: str) -> str:
    result = subprocess.run(
        ["tmux", "-L", socket_name, "capture-pane", "-p", "-t", target],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return result.stdout if result.returncode == 0 else ""


def validate_native_tui_injection(muse_bin: str) -> None:
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        report("positive native TUI injection", False, "tmux is not installed")
        return

    with tempfile.TemporaryDirectory() as root:
        root_path = Path(root)
        socket_name = f"muse-validation-{os.getpid()}"
        target = "validation:0.0"
        run_cwd = root_path / "cwd"
        run_cwd.mkdir()
        env = os.environ.copy()
        env.update(
            {
                "TMUX_TMPDIR": root,
                "XDG_DATA_HOME": str(root_path / "xdg-data"),
                "XDG_CONFIG_HOME": str(root_path / "xdg-config"),
            }
        )
        env.pop("TMUX", None)
        command = f"cd {shlex.quote(str(run_cwd))} && exec " + shlex.join(
            [muse_bin, "--provider", "echo", "--echo-delay-ms", "1", "--trust-workspace"]
        )
        started = subprocess.run(
            [
                tmux_bin,
                "-L",
                socket_name,
                "new-session",
                "-d",
                "-s",
                "validation",
                "-x",
                "120",
                "-y",
                "30",
                command,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if started.returncode != 0:
            report(
                "positive native TUI injection",
                False,
                f"tmux session did not start: {started.stderr.strip()[:160]}",
            )
            return
        try:
            socket_path = next(root_path.glob(f"tmux-*/{socket_name}"), None)
            if socket_path is None:
                report("positive native TUI injection", False, "tmux socket did not appear")
                return

            deadline = time.monotonic() + 8
            pane = ""
            while time.monotonic() < deadline:
                pane = tmux_capture(env, socket_name, target)
                if "Muse Code" in pane and "❯" in pane:
                    break
                time.sleep(0.2)
            if "Muse Code" not in pane:
                report("positive native TUI injection", False, "Muse TUI did not render")
                return

            bridge_dir = root_path / "bridge"
            bridge_dir.mkdir()
            (bridge_dir / "tmux.json").write_text(
                json.dumps({"socket": str(socket_path), "target": target}),
                encoding="utf-8",
            )
            marker = f"muse-native-validation-{os.getpid()}"
            inject_user_message(bridge_dir, content=marker, timeout_s=3)
            deadline = time.monotonic() + 5
            pane = tmux_capture(env, socket_name, target)
            while marker not in pane or f"echo: {marker}" not in pane:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
                pane = tmux_capture(env, socket_name, target)
            report(
                "positive native TUI injection",
                f"echo: {marker}" in pane,
                "submitted draft reached the echo provider"
                if f"echo: {marker}" in pane
                else f"echo missing in pane tail {pane[-240:]!r}",
            )
        finally:
            subprocess.run(
                [tmux_bin, "-L", socket_name, "kill-server"],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )

    with tempfile.TemporaryDirectory() as empty_root:
        try:
            inject_user_message(Path(empty_root), content="should not send", timeout_s=0.1)
        except RuntimeError as exc:
            report(
                "negative missing tmux target",
                "not ready" in str(exc),
                f"rejected as {str(exc)[:160]}",
            )
        else:
            report(
                "negative missing tmux target",
                False,
                "injection unexpectedly succeeded without tmux coordinates",
            )


def main() -> int:
    muse_bin = shutil.which("muse") or str(Path.home() / ".local" / "bin" / "muse")
    if not Path(muse_bin).is_file():
        report("muse CLI prerequisite", False, f"no muse binary at {muse_bin!r}")
        return 1
    try:
        asyncio.run(run_validation(muse_bin))
        validate_native_tui_injection(muse_bin)
    except Exception as exc:  # noqa: BLE001 - validation must print one unambiguous failure
        report("muse validation runtime", False, f"{type(exc).__name__}: {exc}")
    return 1 if _FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
