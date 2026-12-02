"""Parent-owned pricing candidates for a native Codex model producer."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import shlex
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from omnigent.launch_pricing import LaunchPricingIdentity

if TYPE_CHECKING:
    from omnigent.onboarding.provider_config import ProviderEntry

_logger = logging.getLogger(__name__)


def _provider_authority(value: object) -> bytes | None:
    """Keep every configured transport/auth field; a display name is not authority."""
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        return None
    try:
        definition = {
            key: item for key, item in value.items() if key != "name" and item is not None
        }
        for key in (
            "requires_openai_auth",
            "supports_websockets",
            "supports_standalone_web_search",
        ):
            definition.setdefault(key, False)
        return json.dumps(
            definition,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class NativeCodexPricingCandidate:
    """A selected static provider, still requiring the real thread's confirmation."""

    identity: LaunchPricingIdentity = field(repr=False)
    provider_id: str = field(repr=False)
    _authority: bytes = field(repr=False)

    @classmethod
    def capture(
        cls, provider: ProviderEntry, overrides: Sequence[str]
    ) -> NativeCodexPricingCandidate | None:
        """Freeze metadata beside the generated static transport, without minting a token."""
        try:
            config = tomllib.loads("\n".join(overrides))
            provider_id = config.get("model_provider")
            definitions = config.get("model_providers")
            if not isinstance(provider_id, str) or not isinstance(definitions, dict):
                return None
            definition = definitions.get(provider_id)
            if not isinstance(definition, dict):
                return None
            auth = definition.get("auth")
            if not isinstance(auth, dict) or auth.get("command") != "sh":
                return None
            args = auth.get("args")
            if (
                not isinstance(args, list)
                or len(args) != 2
                or args[0] != "-c"
                or not isinstance(args[1], str)
            ):
                return None
            words = shlex.split(args[1])
            if len(words) != 3 or words[:2] != ["printf", "%s"] or not words[2]:
                return None
            authority = _provider_authority(definition)
            if authority is None:
                return None
            return cls(
                LaunchPricingIdentity.from_provider("codex-native", provider),
                provider_id,
                authority,
            )
        except (AttributeError, TypeError, ValueError):
            _logger.warning("Native launch pricing candidate is unavailable")
            return None

    def matching_config(
        self, config: Mapping[str, object], *, launch_cwd: Path | None = None
    ) -> LaunchPricingIdentity | None:
        """Match the owned app-server's startup config; this does not attest a thread."""
        if config.get("model_provider") != self.provider_id:
            return None
        definitions = config.get("model_providers")
        if not isinstance(definitions, dict):
            return None
        authority = _provider_authority(definitions.get(self.provider_id))
        if authority is None:
            return None
        if hmac.compare_digest(authority, self._authority):
            return self.identity
        if launch_cwd is None:
            return None
        from omnigent.spec.types import RetryPolicy

        expected = json.loads(self._authority)
        policy = RetryPolicy()
        expected["request_max_retries"] = policy.max_retries
        expected["stream_max_retries"] = policy.max_retries
        if policy.timeout_per_request_s is not None:
            expected["stream_idle_timeout_ms"] = int(policy.timeout_per_request_s * 1000)
        auth = expected.get("auth")
        if not isinstance(auth, dict):
            return None
        try:
            auth.setdefault("cwd", str(launch_cwd.resolve()))
        except (OSError, RuntimeError):
            return None
        materialized = _provider_authority(expected)
        return (
            self.identity
            if materialized is not None and hmac.compare_digest(authority, materialized)
            else None
        )


class _OwnedProcess(Protocol):
    @property
    def returncode(self) -> int | None: ...


@dataclass(frozen=True)
class NativeCodexUsageBaseline:
    """Raw native counters before this producer was allowed to start another turn."""

    input_tokens: int
    cache_read_input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int = 0

    @classmethod
    def from_usage(cls, value: object) -> NativeCodexUsageBaseline | None:
        """Require a complete native snapshot; a missing counter is not zero."""
        if not isinstance(value, dict):
            return None
        counts: list[int] = []
        for key in ("inputTokens", "cachedInputTokens", "outputTokens", "cacheWriteInputTokens"):
            count = value.get(key, 0) if key == "cacheWriteInputTokens" else value.get(key)
            if type(count) is not int or count < 0:
                return None
            counts.append(count)
        if counts[1] > counts[0]:
            return None
        return cls(*counts)

    def as_report(self) -> dict[str, int]:
        """Keep cumulative raw input inclusive of its cached portion."""
        return {
            "input_tokens": self.input_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "output_tokens": self.output_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
        }


@dataclass
class NativeCodexResumeUsageCapture:
    """Observe a controlled preload while its terminal and new turns are still stopped."""

    thread_id: str
    process: _OwnedProcess = field(repr=False)
    candidate: NativeCodexPricingCandidate = field(repr=False)
    _ready: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    _observed: bool = field(default=False, init=False, repr=False)
    _started: bool = field(default=False, init=False, repr=False)
    _baseline: NativeCodexUsageBaseline | None = field(default=None, init=False, repr=False)

    def observe(self, message: Mapping[str, object]) -> None:
        """A later usage frame cannot repair an invalid first snapshot or an active turn."""
        params = message.get("params")
        if not isinstance(params, dict) or params.get("threadId") != self.thread_id:
            return
        if message.get("method") == "turn/started":
            self._started = True
            self._ready.set()
        elif message.get("method") == "thread/tokenUsage/updated" and not self._observed:
            self._observed = True
            usage = params.get("tokenUsage")
            self._baseline = NativeCodexUsageBaseline.from_usage(
                usage.get("total") if isinstance(usage, dict) else None
            )
            self._ready.set()

    async def wait(self) -> NativeCodexUsageBaseline | None:
        """A missing optional snapshot leaves legacy accounting available."""
        try:
            async with asyncio.timeout(1.0):
                await self._ready.wait()
        except TimeoutError:
            return None
        return None if self._started else self._baseline


@dataclass(frozen=True)
class NativeCodexThreadPricing:
    """Matched startup candidate and thread; use-time and durable usage proof remain."""

    thread_id: str
    identity: LaunchPricingIdentity = field(repr=False)
    usage_baseline: NativeCodexUsageBaseline | None = field(default=None, repr=False)


@dataclass
class NativeCodexPricingOwner:
    """One owned app-server's checked startup authority and thread confirmations."""

    candidate: NativeCodexPricingCandidate = field(repr=False)
    process: _OwnedProcess = field(repr=False)
    _retired: bool = field(default=False, init=False, repr=False)
    _baselines: dict[str, NativeCodexUsageBaseline | None] = field(
        default_factory=dict, init=False, repr=False
    )

    def retire(self) -> None:
        """Fence new confirmations before asynchronous process teardown begins."""
        self._retired = True

    def note_fresh_thread(self, thread_id: str) -> None:
        """Only a controlled fresh launch proves zero, never an unrecognized resume."""
        if not self._retired and self.process.returncode is None and thread_id:
            self._baselines.setdefault(thread_id, NativeCodexUsageBaseline(0, 0, 0))

    def begin_resume_usage(self, thread_id: str) -> NativeCodexResumeUsageCapture | None:
        """Retain the first boundary across later subscriptions to the same producer."""
        if (
            self._retired
            or self.process.returncode is not None
            or not thread_id
            or thread_id in self._baselines
        ):
            return None
        return NativeCodexResumeUsageCapture(thread_id, self.process, self.candidate)

    def finish_resume_usage(
        self,
        capture: NativeCodexResumeUsageCapture,
        baseline: NativeCodexUsageBaseline | None,
    ) -> None:
        """Late replies from an old process cannot seed its replacement's counters."""
        if (
            not self._retired
            and self.process is capture.process
            and self.candidate is capture.candidate
            and self.process.returncode is None
        ):
            self._baselines.setdefault(capture.thread_id, baseline)

    def confirm_thread(
        self, thread_id: str, response: Mapping[str, object]
    ) -> NativeCodexThreadPricing | None:
        """Require the subscribed thread and every returned provider claim to match."""
        if self._retired or self.process.returncode is not None or not thread_id:
            return None
        result = response.get("result")
        if not isinstance(result, dict) or "error" in response:
            return None
        thread = result.get("thread")
        if not isinstance(thread, dict) or thread.get("id") != thread_id:
            return None
        providers = [
            value["modelProvider"] for value in (result, thread) if "modelProvider" in value
        ]
        if not providers or any(value != self.candidate.provider_id for value in providers):
            return None
        return NativeCodexThreadPricing(
            thread_id, self.candidate.identity, self._baselines.get(thread_id)
        )
