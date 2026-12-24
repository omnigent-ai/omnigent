"""BenchEnvironment with every production network hop routed through a FaultProxy.

Hops (one proxy each, so faults can target one hop):

- ``client``: the benchmark client (stands in for CLI/SDK/TUI) -> server.
- ``runner``: the boot runner's tunnel + HTTP -> server (``RUNNER_SERVER_URL``).
- ``host``: the ``omni host`` daemon tunnel -> server. Runners the host launches
  inherit the host's server URL, so their tunnels also ride this proxy.
- ``browser``: for Playwright/browser clients (``hub.url("browser")``).

server -> mock LLM stays direct (that is provider latency, not ours).
"""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dev.benchmarks.omnigent.environment import BenchEnvironment

from .fault_proxy import ProxyHub

HOPS = ("client", "runner", "host", "browser")


class NetworkBenchEnvironment(BenchEnvironment):
    """Same lifecycle as :class:`BenchEnvironment`; adds :attr:`hub`."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.hub = ProxyHub()
        self.direct_url = ""

    @contextlib.contextmanager
    def _base_url_as(self, url: str) -> Iterator[None]:
        saved = self.base_url
        self.base_url = url
        try:
            yield
        finally:
            self.base_url = saved

    def _spawn_server(
        self, port: int, base_env: dict[str, str], binding_token: str, artifact_dir: Path
    ) -> subprocess.Popen[bytes]:
        proc = super()._spawn_server(port, base_env, binding_token, artifact_dir)
        self.direct_url = self.base_url
        upstream = urlparse(self.direct_url)
        for hop in HOPS:
            self.hub.add(hop, "127.0.0.1", upstream.port or 80)
        # Readiness polling and everything after boot goes through the client hop.
        self.base_url = self.hub.url("client")
        return proc

    def _spawn_runner_process(self, *args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        with self._base_url_as(self.hub.url("runner")):
            return super()._spawn_runner_process(*args, **kwargs)

    def _spawn_host(self, base_env: dict[str, str]) -> subprocess.Popen[bytes]:
        with self._base_url_as(self.hub.url("host")):
            return super()._spawn_host(base_env)

    def _stop(self) -> None:
        try:
            super()._stop()
        finally:
            self.hub.close()
