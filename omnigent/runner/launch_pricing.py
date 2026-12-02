"""Optional acknowledgement of the immutable identity on a real harness client."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from uuid import UUID, uuid5

import httpx

from omnigent.launch_pricing import HarnessInvocation, RuntimePricingReceipt

_logger = logging.getLogger(__name__)


class RunnerLaunchPricing:
    """Keep tunnel admissions separate from the lifetime of surviving subprocesses."""

    def __init__(self, server_client: httpx.AsyncClient | None) -> None:
        self._server_client = server_client
        self._admissions: dict[str, str] = {}
        self._lifetimes: dict[str, object] = {}
        self._accepted: dict[tuple[str, str], str] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._history_before: dict[str, int] = {}
        self._worker_peers: dict[tuple[str, str], tuple[UUID, str]] = {}

    def bind_admission(self, session_id: str, admission_id: str | None) -> None:
        """Older envelopes disable reporting; a reconnect retains prior acknowledgements."""
        if admission_id is None or self._admissions.get(session_id) != admission_id:
            self._history_before.pop(session_id, None)
        if admission_id is None:
            self._admissions.pop(session_id, None)
        else:
            self._lifetimes.setdefault(session_id, object())
            self._admissions[session_id] = admission_id

    async def context_for(self, session_id: str, client: httpx.AsyncClient) -> str | None:
        """Report this client's process, never the provider a newer spawn would select."""
        invocation = getattr(client, "launch_pricing_invocation", None)
        if not isinstance(invocation, HarnessInvocation) or invocation.requires_runtime_receipt:
            return None
        return await self._context_for_invocation(session_id, invocation)

    async def worker_headers_for(
        self, session_id: str, client: httpx.AsyncClient
    ) -> dict[str, str]:
        """Opt in using the original worker's candidate, never a later spawn environment."""
        invocation = getattr(client, "launch_pricing_invocation", None)
        if (
            not isinstance(invocation, HarnessInvocation)
            or not invocation.requires_runtime_receipt
            or invocation.identity.harness != "claude-sdk"
            or invocation.identity.provider_name is None
            or invocation.transport is None
            or self._server_client is None
        ):
            return {}
        lifetime = self._lifetimes.get(session_id)
        if lifetime is None:
            return {}
        key = (session_id, invocation.id)
        async with self._locks.setdefault(key, asyncio.Lock()):
            admission = self._admissions.get(session_id)
            if admission is None or self._lifetimes.get(session_id) is not lifetime:
                return {}
            peer = self._worker_peers.get(key)
            if peer is None:
                challenge = hashlib.sha256(invocation.id.encode()).hexdigest()
                try:
                    response = await client.post(
                        f"/v1/sessions/{session_id}/runtime-pricing",
                        json={"version": 1, "challenge": challenge},
                        timeout=3.0,
                    )
                    response.raise_for_status()
                    payload = response.json()
                    if (
                        not isinstance(payload, dict)
                        or type(payload.get("version")) is not int
                        or payload["version"] != 1
                        or payload.get("challenge") != challenge
                        or not isinstance(payload.get("issuer_id"), str)
                    ):
                        return {}
                    peer = (UUID(payload["issuer_id"]), challenge)
                except (httpx.HTTPError, TypeError, ValueError):
                    return {}
                if (
                    self._lifetimes.get(session_id) is not lifetime
                    or self._admissions.get(session_id) != admission
                ):
                    return {}
                self._worker_peers[key] = peer
            return {"x-omnigent-runtime-pricing": peer[1]}

    async def context_for_receipt(
        self, session_id: str, client: httpx.AsyncClient, raw_receipt: object
    ) -> str | None:
        """Match a connected transport before acknowledging its original provider prices."""
        invocation = getattr(client, "launch_pricing_invocation", None)
        if (
            not isinstance(invocation, HarnessInvocation)
            or not invocation.requires_runtime_receipt
            or invocation.transport is None
            or invocation.sequence <= 0
            or invocation.sequence >= 2**63
            or invocation.sequence % 2**32
        ):
            return None
        peer = self._worker_peers.get((session_id, invocation.id))
        if peer is None or self._admissions.get(session_id) is None:
            return None
        try:
            receipt = RuntimePricingReceipt.model_validate(raw_receipt)
        except ValueError:
            return None
        if receipt.issuer_id != peer[0] or not hmac.compare_digest(
            receipt.transport_digest, invocation.transport.fingerprint(peer[1])
        ):
            return None
        connected = HarnessInvocation(
            id=uuid5(UUID(invocation.id), f"{receipt.issuer_id}:{receipt.connection_id}").hex,
            sequence=invocation.sequence + receipt.sequence,
            identity=invocation.identity,
        )
        return await self._context_for_invocation(session_id, connected)

    async def _context_for_invocation(
        self, session_id: str, invocation: HarnessInvocation
    ) -> str | None:
        lifetime = self._lifetimes.get(session_id)
        if lifetime is None or self._server_client is None:
            return None
        key = (session_id, invocation.id)
        async with self._locks.setdefault(key, asyncio.Lock()):
            if self._lifetimes.get(session_id) is not lifetime:
                return None
            admission = self._admissions.get(session_id)
            if admission is None:
                return None
            if key in self._accepted:
                return self._accepted[key]
            report = {
                "admission_id": admission,
                "invocation_id": invocation.id,
                "sequence": invocation.sequence,
                "identity": invocation.identity.model_dump(mode="json"),
                "baseline": {},
            }
            boundary = self._history_before.get(session_id)
            if boundary is not None and invocation.sequence < boundary:
                report["historical"] = True
            try:
                response = await self._server_client.post(
                    f"/v1/sessions/{session_id}/launch-pricing",
                    json=report,
                    timeout=3.0,
                )
                response.raise_for_status()
                payload = response.json()
                context_id = UUID(payload["context_id"]).hex
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                _logger.warning(
                    "Launch pricing acknowledgement unavailable; retaining legacy accounting",
                    extra={"session_id": session_id},
                )
                return None
            if (
                self._lifetimes.get(session_id) is not lifetime
                or self._admissions.get(session_id) != admission
            ):
                return None
            self._accepted[key] = context_id
            advertised = payload.get("historical_before")
            if (
                type(advertised) is str
                and advertised.isascii()
                and advertised.isdecimal()
                and len(advertised) <= 19
            ):
                threshold = int(advertised)
                if str(threshold) == advertised and threshold < 2**63:
                    self._history_before[session_id] = max(
                        self._history_before.get(session_id, 0), threshold
                    )
            return context_id

    def forget_session(self, session_id: str) -> None:
        """Release session-local bookkeeping after its streams have been closed."""
        self._admissions.pop(session_id, None)
        self._lifetimes.pop(session_id, None)
        self._history_before.pop(session_id, None)
        for key in [key for key in self._accepted if key[0] == session_id]:
            self._accepted.pop(key, None)
        for key in [key for key in self._locks if key[0] == session_id]:
            self._locks.pop(key, None)
        for key in [key for key in self._worker_peers if key[0] == session_id]:
            self._worker_peers.pop(key, None)
