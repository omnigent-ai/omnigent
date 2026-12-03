#!/usr/bin/env python3
"""Validate the Muse MSP harness against a real local ``muse serve`` binary."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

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


def main() -> int:
    muse_bin = shutil.which("muse") or str(Path.home() / ".local" / "bin" / "muse")
    if not Path(muse_bin).is_file():
        report("muse CLI prerequisite", False, f"no muse binary at {muse_bin!r}")
        return 1
    try:
        asyncio.run(run_validation(muse_bin))
    except Exception as exc:  # noqa: BLE001 - validation must print one unambiguous failure
        report("muse validation runtime", False, f"{type(exc).__name__}: {exc}")
    return 1 if _FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
