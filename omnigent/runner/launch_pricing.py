"""Optional acknowledgement of the immutable identity on a real harness client."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

import httpx

from omnigent.launch_pricing import HarnessInvocation, RuntimePricingReceipt

if TYPE_CHECKING:
    from omnigent.harnesses.codex_native.pricing import (
        NativeCodexPricingOwner,
        NativeCodexPricingPublisher,
        NativeCodexSessionPricing,
        NativeCodexThreadPricing,
    )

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
        self._native_process_sequences: dict[tuple[str, str], int] = {}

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

    def native_reporting_available(self, session_id: str) -> bool:
        """Only a modern admitted session should install the optional native pricing hook."""
        return (
            self._server_client is not None
            and self._admissions.get(session_id) is not None
            and self._lifetimes.get(session_id) is not None
        )

    def prepare_native(
        self,
        session_id: str,
        owner: NativeCodexPricingOwner,
        *,
        reserve_sequence: Callable[[str], int | None],
        agent_id: str | None = None,
    ) -> None:
        """Bind one process-order slot and the current session lifetime before model work."""
        from omnigent.harnesses.codex_native.pricing import (
            NativeCodexPricingOwner,
            NativeCodexSessionPricing,
        )

        lifetime = self._lifetimes.get(session_id)
        if (
            not isinstance(owner, NativeCodexPricingOwner)
            or not self.native_reporting_available(session_id)
            or lifetime is None
        ):
            return

        def prepare_session(target_session_id: str) -> NativeCodexSessionPricing | None:
            target_lifetime = self._lifetimes.get(target_session_id)
            if target_lifetime is None or not self.native_reporting_available(target_session_id):
                return None
            process_sequence = reserve_sequence(target_session_id)
            if (
                type(process_sequence) is not int
                or not 0 < process_sequence < 2**63
                or process_sequence % 2**32
            ):
                return None

            async def publish(binding: NativeCodexThreadPricing) -> str | None:
                if self._lifetimes.get(target_session_id) is not target_lifetime:
                    return None
                return await self.context_for_native(
                    target_session_id, owner, binding, process_sequence=process_sequence
                )

            return NativeCodexSessionPricing(
                target_session_id,
                publish,
                lambda: (
                    self._lifetimes.get(target_session_id) is target_lifetime
                    and self.native_reporting_available(target_session_id)
                ),
            )

        def prepare() -> NativeCodexPricingPublisher | None:
            prepared = prepare_session(session_id)
            return prepared.publish if prepared is not None else None

        def admit_child(
            parent_id: str, child_id: str, thread_id: str, response: Mapping[str, object]
        ) -> bool:
            return self.admit_native_child(
                owner,
                parent_session_id=parent_id,
                child_session_id=child_id,
                thread_id=thread_id,
                response=response,
                agent_id=agent_id,
            )

        owner.prepare_publisher(
            prepare,
            session_id=session_id,
            is_current=lambda: (
                self._lifetimes.get(session_id) is lifetime
                and self._admissions.get(session_id) is not None
                and self._server_client is not None
            ),
            prepare_session=prepare_session,
            admit_child=admit_child if agent_id is not None else None,
        )

    def admit_native_child(
        self,
        owner: NativeCodexPricingOwner,
        *,
        parent_session_id: str,
        child_session_id: str,
        thread_id: str,
        response: Mapping[str, object],
        agent_id: str | None,
    ) -> bool:
        """Match the server's child envelope before reserving its independent publisher."""
        from omnigent._wrapper_labels import CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY
        from omnigent.runner.session_init_protocol import parse_runner_session_init_envelope

        if (
            not owner._live()
            or agent_id is None
            or not owner._session_publisher_current(parent_session_id)
            or not child_session_id
            or child_session_id == parent_session_id
            or response.get("child_session_id") != child_session_id
            or not thread_id
            or owner._usage_modes.get((child_session_id, thread_id)) == "legacy"
            or owner._thread_sessions.get(thread_id) not in {None, child_session_id}
        ):
            return False
        existing = owner._session_publishers.get(child_session_id)
        if existing is not None and not existing.is_current():
            return False
        try:
            envelope = parse_runner_session_init_envelope(dict(response))
        except ValueError:
            return False
        if (
            envelope is None
            or envelope.session_id != child_session_id
            or envelope.agent_id != agent_id
            or envelope.snapshot.parent_session_id != parent_session_id
            or envelope.snapshot.labels.get(CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY) != thread_id
            or envelope.launch_pricing_admission_id is None
        ):
            return False
        admission = envelope.launch_pricing_admission_id
        try:
            if UUID(admission).hex != admission:
                return False
        except ValueError:
            return False
        if self._admissions.get(child_session_id) not in {None, admission}:
            return False
        self.bind_admission(child_session_id, admission)
        return owner.prepare_thread_session(child_session_id, thread_id)

    async def context_for_native(
        self,
        session_id: str,
        owner: NativeCodexPricingOwner,
        binding: NativeCodexThreadPricing,
        *,
        process_sequence: int,
    ) -> str | None:
        """Acknowledge a checked native receipt using its reserved process-order slot."""
        from omnigent.harnesses.codex_native.pricing import (
            NativeCodexPricingOwner,
            NativeCodexThreadPricing,
        )

        if (
            not isinstance(owner, NativeCodexPricingOwner)
            or not isinstance(binding, NativeCodexThreadPricing)
            or not owner.is_current(binding)
            or binding.usage_baseline is None
            or type(process_sequence) is not int
            or not 0 < process_sequence < 2**63
            or process_sequence % 2**32
            or not 0 < binding.sequence < 2**32
            or self._server_client is None
            or self._admissions.get(session_id) is None
            or session_id not in self._lifetimes
            or not owner.claim_publication(binding, session_id, process_sequence)
        ):
            return None
        key = (session_id, binding.invocation_id)
        reserved = self._native_process_sequences.setdefault(key, process_sequence)
        if reserved != process_sequence:
            return None
        invocation = HarnessInvocation(
            binding.invocation_id, process_sequence + binding.sequence, binding.identity
        )
        return await self._context_for_invocation(
            session_id,
            invocation,
            baseline=binding.usage_baseline.as_report(),
            is_current=lambda: owner.is_current(binding),
        )

    async def _context_for_invocation(
        self,
        session_id: str,
        invocation: HarnessInvocation,
        *,
        baseline: Mapping[str, int] | None = None,
        is_current: Callable[[], bool] | None = None,
    ) -> str | None:
        lifetime = self._lifetimes.get(session_id)
        if (
            lifetime is None
            or self._server_client is None
            or (is_current is not None and not is_current())
        ):
            return None
        key = (session_id, invocation.id)
        async with self._locks.setdefault(key, asyncio.Lock()):
            if self._lifetimes.get(session_id) is not lifetime or (
                is_current is not None and not is_current()
            ):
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
                "baseline": dict(baseline) if baseline is not None else {},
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
                or (is_current is not None and not is_current())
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
        for key in [key for key in self._native_process_sequences if key[0] == session_id]:
            self._native_process_sequences.pop(key, None)
