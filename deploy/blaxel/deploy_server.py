"""Deploy an Omnigent server into a Blaxel sandbox behind a public preview URL.

Configuration comes from environment variables so secrets never appear in argv:
``OMNIGENT_BLAXEL_SERVER_NAME``, ``OMNIGENT_BLAXEL_SERVER_TTL`` (default ``24h``),
``OMNIGENT_BLAXEL_SERVER_PORT`` (default ``8000``), ``OMNIGENT_BLAXEL_HOST_IMAGE``
and ``OMNIGENT_ADMIN_PASSWORD``. Prints ``server_url=<url>`` on success.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from omnigent.onboarding.sandboxes import build_wheels, ship_wheels
from omnigent.onboarding.sandboxes.blaxel import DEFAULT_BLAXEL_HOST_IMAGE, BlaxelSandboxLauncher
from omnigent.onboarding.sandboxes.bootstrap import DEFAULT_WHEELS_TGZ

_HEALTH_TIMEOUT_S = 300


def _wait_healthy(url: str) -> None:
    deadline = time.monotonic() + _HEALTH_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=10) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(5)
    raise RuntimeError(f"server did not become healthy within {_HEALTH_TIMEOUT_S}s at {url}")


def main() -> None:
    from blaxel.core import SyncSandboxInstance

    name = os.environ.get("OMNIGENT_BLAXEL_SERVER_NAME") or "omnigent-server"
    port = int(os.environ.get("OMNIGENT_BLAXEL_SERVER_PORT") or "8000")
    image = os.environ.get("OMNIGENT_BLAXEL_HOST_IMAGE") or DEFAULT_BLAXEL_HOST_IMAGE
    ttl = os.environ.get("OMNIGENT_BLAXEL_SERVER_TTL") or "24h"

    sandbox = SyncSandboxInstance.create(
        {
            "name": name,
            "image": image,
            "memory": 4096,
            "ttl": ttl,
            "ports": [{"name": "omnigent", "target": port, "protocol": "HTTP"}],
            "labels": {"managed-by": "omnigent-server-deploy"},
        }
    )
    sandbox_id = str(sandbox.metadata.name or name)
    try:
        # The stock host image has no web UI; install this checkout's wheels (built with it).
        launcher = BlaxelSandboxLauncher()
        launcher.attach(sandbox_id)
        wheels_tgz = Path(DEFAULT_WHEELS_TGZ)
        build_wheels(
            Path(__file__).resolve().parents[2],
            tgz_path=wheels_tgz,
            pypi_proxy=launcher.wheel_build_index_url,
        )
        ship_wheels(launcher, sandbox_id, wheels_tgz=wheels_tgz)
        # The overlay skips dependencies; add any the checkout needs beyond the image's.
        launcher.run(
            sandbox_id,
            "pip install --quiet --no-warn-script-location /tmp/oa-wheels/omnigent-*.whl",
        )
        env = {}
        if os.environ.get("OMNIGENT_ADMIN_PASSWORD"):
            env["OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD"] = os.environ["OMNIGENT_ADMIN_PASSWORD"]
        sandbox.process.exec(
            {
                "name": "omnigent-server",
                "command": (
                    "export PATH=$HOME/.local/bin:$PATH; "
                    f"omnigent server --host 0.0.0.0 --port {port} --no-open"
                ),
                "env": env,
                "wait_for_completion": False,
                "keep_alive": True,
                "timeout": 0,
            }
        )
        preview = sandbox.previews.create(
            {
                "metadata": {"name": "omnigent-server"},
                "spec": {"port": port, "public": True},
            }
        )
        url = str(preview.spec.url).rstrip("/")
        _wait_healthy(url)
    except Exception:
        try:
            print(sandbox.process.logs("omnigent-server"), file=sys.stderr)
        except Exception as log_exc:  # noqa: BLE001
            print(f"could not read server logs: {log_exc}", file=sys.stderr)
        SyncSandboxInstance.delete(sandbox_id)
        raise
    print(f"sandbox_id={sandbox_id}")
    print(f"server_url={url}")


if __name__ == "__main__":
    main()
