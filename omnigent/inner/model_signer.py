"""Trusted runner-to-signer lifecycle contract."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR

from . import _proc
from ._subprocess_lifecycle import close_subprocess_transport, terminate_subprocess
from .model_auth import (
    PROVIDER_AUTH_REQUIRED,
    ProviderAuthRequired,
    _validated_authority,
)
from .model_egress import (
    FrozenModelRoute,
    ProviderModelBinding,
    resolve_model_routes,
)
from .model_signing import SIGNER_EVENT_PREFIX

logger = logging.getLogger(__name__)

_READINESS_TIMEOUT_SECONDS = 15.0
_MAX_SIGNER_EVENT_LINE_BYTES = 4096
_SHUTDOWN_TIMEOUT_SECONDS = 6.0
_READINESS_KEYS = frozenset(
    {
        "status",
        "relay_port",
        "socket_path",
        "ca_bundle_path",
        "placeholder",
    }
)
_AUTH_ERROR_KEYS = frozenset({"status", "code"})
_PLACEHOLDER_RE = re.compile(r"oa_cred_[A-Za-z0-9_-]{1,256}\Z")


class SignerStartError(RuntimeError):
    """Signer failed before returning validated readiness."""


@dataclass(frozen=True)
class SignerLaunchConfig:
    """Non-secret policy sent from the runner to the signer."""

    binding_id: str
    endpoint: str
    routes: tuple[FrozenModelRoute, ...]
    auth_profile: str | None = None

    def __post_init__(self) -> None:
        endpoint = urlsplit(self.endpoint)
        endpoint_prefix = endpoint.path.rstrip("/")
        if (
            endpoint.scheme != "https"
            or endpoint.hostname is None
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.port not in (None, 443)
            or endpoint.query
            or endpoint.fragment
            or endpoint.path in ("", "/")
            or len(self.routes) != 1
            or self.routes[0].method != "POST"
            or self.routes[0].host != endpoint.hostname.lower()
            or self.routes[0].path != f"{endpoint_prefix}/responses"
        ):
            raise ValueError("signer authority must be exact POST trusted /responses")
        if self.binding_id == "databricks-ucode-v1":
            if self.auth_profile is None:
                raise ValueError("ucode signer requires trusted host and profile")
            _validated_authority(f"https://{endpoint.hostname}", self.auth_profile)
        elif self.auth_profile is not None:
            raise ValueError("test signer must not carry an authentication profile")

    @classmethod
    def from_trusted_authority(
        cls,
        *,
        binding_id: str,
        provider: ProviderModelBinding,
        trusted_session_endpoint: str,
        operator_model_egress: Sequence[str],
        auth_profile: str | None = None,
    ) -> SignerLaunchConfig:
        """Build a signer launch from the explicit three-way authority intersection."""
        return cls(
            binding_id=binding_id,
            endpoint=trusted_session_endpoint,
            routes=resolve_model_routes(
                provider=provider,
                trusted_session_endpoint=trusted_session_endpoint,
                operator_model_egress=operator_model_egress,
            ),
            auth_profile=auth_profile,
        )

    def to_jsonable(self) -> dict[str, object]:
        """Return the strict non-secret child configuration."""
        payload: dict[str, object] = {
            "binding_id": self.binding_id,
            "endpoint": self.endpoint,
            "routes": [
                {"method": route.method, "host": route.host, "path": route.path}
                for route in self.routes
            ],
        }
        if self.auth_profile is not None:
            payload["auth_profile"] = self.auth_profile
        return payload


@dataclass(frozen=True)
class SignerReadiness:
    """Non-secret capabilities returned after signer preflight."""

    relay_port: int
    socket_path: Path
    ca_bundle_path: Path
    placeholder: str

    def __post_init__(self) -> None:
        if type(self.relay_port) is not int or not 1 <= self.relay_port <= 65535:
            raise ValueError("signer relay port is invalid")
        if not self.socket_path.is_absolute() or not self.ca_bundle_path.is_absolute():
            raise ValueError("signer readiness paths must be absolute")
        if _PLACEHOLDER_RE.fullmatch(self.placeholder) is None:
            raise ValueError("signer placeholder is malformed")


class ModelSignerSession(Protocol):
    """Signer process interface held by one Codex session."""

    async def start(self) -> SignerReadiness:
        """Preflight credentials and return only non-secret readiness."""

    async def wait(self) -> int:
        """Wait for signer process exit."""

    async def close(self) -> None:
        """Invalidate forwarding and terminate signer helpers."""


def _signer_child_argv() -> list[str]:
    return [sys.executable, "-P", "-m", "omnigent.inner.model_signer_service"]


async def _log_signer_events(stream: asyncio.StreamReader) -> None:
    """Drain the signer's stderr, logging only its bounded, prefixed event lines."""
    prefix = SIGNER_EVENT_PREFIX.encode()
    while True:
        try:
            line = await stream.readline()
        except ValueError:
            # A line past the stream limit is not an event; skip what was buffered.
            continue
        if not line:
            return
        if len(line) > _MAX_SIGNER_EVENT_LINE_BYTES or not line.startswith(prefix):
            continue
        try:
            event = json.loads(line[len(prefix) :])
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(event, dict) and event.get("event") == "tool_declarations_dropped":
            logger.warning(
                "model signer dropped tool declarations of unsupported types %s",
                event.get("types"),
            )


class SubprocessModelSigner:
    """Strict runner-side supervisor for the trusted signer process."""

    def __init__(self, config: SignerLaunchConfig) -> None:
        self._config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._readiness: SignerReadiness | None = None
        self._events_task: asyncio.Task[None] | None = None

    async def start(self) -> SignerReadiness:
        if self._proc is not None:
            raise SignerStartError("model signer has already been started")
        config_bytes = json.dumps(
            self._config.to_jsonable(),
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, config_bytes)
        finally:
            os.close(write_fd)

        env = {
            name: value
            for name in ("HOME", "PATH", "LANG", "LC_ALL", "TZ", CLIENT_SURFACE_ENV_VAR)
            if (value := os.environ.get(name)) is not None
        }
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *_signer_child_argv(),
                "--config-fd",
                str(read_fd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                # Read only for the signer's event lines; the rest is discarded unread.
                stderr=asyncio.subprocess.PIPE,
                env=env,
                pass_fds=(read_fd,),
                **_proc.spawn_kwargs(),
            )
            _proc.remember_process_group(self._proc)
        finally:
            with contextlib.suppress(OSError):
                os.close(read_fd)
        if self._proc.stderr is not None:
            self._events_task = asyncio.create_task(_log_signer_events(self._proc.stderr))

        try:
            assert self._proc.stdout is not None
            line = await asyncio.wait_for(
                self._proc.stdout.readline(),
                timeout=_READINESS_TIMEOUT_SECONDS,
            )
            if not line:
                raise SignerStartError("model signer exited before readiness")
            if len(line) > 16_384:
                raise SignerStartError("model signer returned oversized readiness")
            readiness = _parse_readiness(line, self._config)
        except BaseException:
            await self._abort()
            raise
        self._readiness = readiness
        return readiness

    async def wait(self) -> int:
        proc = self._proc
        if proc is None:
            raise SignerStartError("model signer has not been started")
        return await proc.wait()

    async def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.returncode is None and proc.stdin is not None:
                try:
                    proc.stdin.write(b"shutdown\n")
                    await asyncio.wait_for(proc.stdin.drain(), timeout=1)
                except (TimeoutError, BrokenPipeError, ConnectionError):
                    pass
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=_SHUTDOWN_TIMEOUT_SECONDS)
                except TimeoutError:
                    await terminate_subprocess(
                        proc,
                        terminate_timeout=2,
                        kill_timeout=1,
                        label="model signer",
                    )
                else:
                    _proc.kill_tree(proc)
            else:
                await terminate_subprocess(
                    proc,
                    terminate_timeout=0,
                    kill_timeout=1,
                    label="model signer",
                )
        finally:
            if proc.returncode is None:
                _proc.kill_tree(proc)
            close_subprocess_transport(proc)
            self._readiness = None
            await self._stop_events()

    async def _stop_events(self) -> None:
        task, self._events_task = self._events_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _abort(self) -> None:
        proc = self._proc
        if proc is None:
            return
        await self._stop_events()
        try:
            await terminate_subprocess(
                proc,
                terminate_timeout=2,
                kill_timeout=1,
                label="model signer startup",
            )
        finally:
            if proc.returncode is None:
                _proc.kill_tree(proc)
            close_subprocess_transport(proc)


def _parse_readiness(line: bytes, config: SignerLaunchConfig) -> SignerReadiness:
    try:
        payload = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SignerStartError("model signer returned invalid readiness") from exc
    if (
        isinstance(payload, dict)
        and set(payload) == _AUTH_ERROR_KEYS
        and payload.get("status") == "error"
        and payload.get("code") == PROVIDER_AUTH_REQUIRED
        and config.auth_profile is not None
    ):
        endpoint = urlsplit(config.endpoint)
        assert endpoint.hostname is not None
        raise ProviderAuthRequired.for_authority(
            f"https://{endpoint.hostname}", config.auth_profile
        )
    if not isinstance(payload, dict) or set(payload) != _READINESS_KEYS:
        raise SignerStartError("model signer returned invalid readiness fields")
    if payload.get("status") != "ready":
        raise SignerStartError("model signer did not become ready")
    if (
        type(payload["relay_port"]) is not int
        or not isinstance(payload["socket_path"], str)
        or not isinstance(payload["ca_bundle_path"], str)
        or not isinstance(payload["placeholder"], str)
    ):
        raise SignerStartError("model signer returned invalid readiness values")
    try:
        return SignerReadiness(
            relay_port=payload["relay_port"],
            socket_path=Path(payload["socket_path"]),
            ca_bundle_path=Path(payload["ca_bundle_path"]),
            placeholder=payload["placeholder"],
        )
    except (TypeError, ValueError) as exc:
        raise SignerStartError("model signer returned invalid readiness values") from exc
