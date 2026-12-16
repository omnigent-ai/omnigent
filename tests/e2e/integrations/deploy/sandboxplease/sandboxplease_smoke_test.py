#!/usr/bin/env python3
"""
Smoke test for the SandboxPlease sandbox provider.

Drives the real :class:`~omnigent.onboarding.sandboxes.sandboxplease.SandboxPleaseSandboxLauncher`
against a live sandbox: provision -> run (exit codes, env passthrough) -> put
+ read-back -> stream_exec -> detached background process -> attach ->
terminate (idempotent) -> is_running.

By default it pins the sandbox to E2B with fallbacks off and boots
``sandboxplease/base``, so it needs no Omnigent host image. Pass
``--sandbox auto --template ghcr.io/omnigent-ai/omnigent-host:latest`` to
smoke the host image on whichever provider SandboxPlease picks.

    pip install 'omnigent[sandboxplease]'
    export SANDBOXPLEASE_API_KEY=...
    python tests/e2e/integrations/deploy/sandboxplease/sandboxplease_smoke_test.py

Exit code 0 = every primitive worked; 1 = a check failed; 2 = setup error.
"""

from __future__ import annotations

import argparse
import base64
import os
import sys
import tempfile
import time
from pathlib import Path

try:
    from omnigent.onboarding.sandboxes.sandboxplease import SandboxPleaseSandboxLauncher
except ImportError as exc:  # pragma: no cover - environment guard
    print(f"ERROR: cannot import the launcher ({exc}).", file=sys.stderr)
    print("Run from the repo root with omnigent installed.", file=sys.stderr)
    raise SystemExit(2) from exc


def _check(failures: list[str], ok: bool, label: str) -> None:
    """Record and print one check result."""
    print(f"    {'✓' if ok else '✗'} {label}", flush=True)
    if not ok:
        failures.append(label)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox", default="e2b", help="auto, a provider, or provider/size")
    parser.add_argument("--template", default="sandboxplease/base")
    parser.add_argument("--keep", action="store_true", help="don't terminate at the end")
    args = parser.parse_args()

    if not os.environ.get("SANDBOXPLEASE_API_KEY"):
        print("ERROR: set SANDBOXPLEASE_API_KEY", file=sys.stderr)
        return 2
    os.environ.setdefault("OMNIGENT_SANDBOXPLEASE_MAX_LIFETIME_S", "900")

    marker_name = "OMNIGENT_SANDBOXPLEASE_SMOKE_MARKER"
    marker_value = f"smoke-{int(time.time())}"
    os.environ[marker_name] = marker_value

    provider_name = args.sandbox.split("/", 1)[0]
    routing = (
        None if provider_name == "auto" else {"only": [provider_name], "allow_fallbacks": False}
    )
    launcher = SandboxPleaseSandboxLauncher(
        template=args.template, env=[marker_name], sandbox=args.sandbox, provider=routing
    )
    name = f"smoke-{int(time.time())}"
    print(f"▸ SandboxPlease launcher smoke  sandbox={args.sandbox}  template={args.template}")

    sandbox_id: str | None = None
    failures: list[str] = []
    try:
        print("\n[1/7] prepare + provision")
        launcher.prepare()
        sandbox_id = launcher.provision(name)
        _check(failures, bool(sandbox_id), f"provisioned sandbox_id={sandbox_id}")

        print("\n[2/7] run: output, exit codes, env passthrough")
        result = launcher.run(sandbox_id, f'uname -sm; printf %s "${marker_name}"')
        _check(failures, result.returncode == 0, "run exit code 0")
        _check(failures, marker_value in result.stdout, "injected env var visible inside sandbox")
        failed = launcher.run(sandbox_id, "echo to-stderr >&2; exit 7", check=False)
        _check(failures, failed.returncode == 7, "non-zero exit surfaced as returncode 7")
        _check(failures, "to-stderr" in failed.stderr, "stderr captured on failing command")

        print("\n[3/7] put: write a binary file and read it back")
        payload = b"sandboxplease-omnigent-smoke\x00\x01binary\n"
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(payload)
            local = Path(tmp.name)
        try:
            launcher.put(sandbox_id, local, "/tmp/oa-smoke.bin")
        finally:
            local.unlink(missing_ok=True)
        readback = launcher.run(sandbox_id, "base64 -w0 /tmp/oa-smoke.bin")
        _check(
            failures,
            base64.b64decode(readback.stdout.strip()) == payload,
            "uploaded file bytes match read-back",
        )

        print("\n[4/7] stream_exec: combined stdout+stderr line stream")
        process = launcher.stream_exec(sandbox_id, "echo out-line; sleep 1; echo err-line >&2")
        streamed = "".join(process.lines)
        _check(failures, process.wait() == 0, "stream_exec exit code 0")
        _check(
            failures,
            "out-line" in streamed and "err-line" in streamed,
            "stream_exec merged stdout and stderr",
        )

        print("\n[5/7] run_background: a detached process outlives its exec")
        launcher.run_background(sandbox_id, "sleep 300", log_path="/tmp/oa-smoke-bg.log")
        time.sleep(3)
        alive = launcher.run(sandbox_id, "pgrep -f 'sleep 300' >/dev/null", check=False)
        _check(failures, alive.returncode == 0, "background process still running")

        print("\n[6/7] attach + is_running from a fresh launcher")
        fresh = SandboxPleaseSandboxLauncher()
        fresh.attach(sandbox_id)
        _check(failures, fresh.is_running(sandbox_id) is True, "is_running reports True")

    except Exception as exc:
        failures.append(f"FATAL: {type(exc).__name__}: {exc}")
    finally:
        if sandbox_id is not None and not args.keep:
            print("\n[7/7] terminate (idempotent)")
            try:
                launcher.terminate(sandbox_id)
                launcher.terminate(sandbox_id)
                _check(
                    failures,
                    SandboxPleaseSandboxLauncher().is_running(sandbox_id) is False,
                    f"terminated {sandbox_id}; second call was a no-op",
                )
            except Exception as exc:
                failures.append(f"cleanup failed for {sandbox_id}: {exc}")
        elif sandbox_id is not None:
            print(f"\n[cleanup] --keep set; leaving {sandbox_id} running")

    print("\n" + "=" * 60)
    if failures:
        print("SMOKE TEST FAILED:")
        for failure in failures:
            print(f"  ✗ {failure}")
        return 1
    print("SMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
