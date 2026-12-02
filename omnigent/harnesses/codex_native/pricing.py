"""Parent-owned pricing candidates for a native Codex model producer."""

from __future__ import annotations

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
class NativeCodexThreadPricing:
    """Matched startup candidate and thread; use-time and durable usage proof remain."""

    thread_id: str
    identity: LaunchPricingIdentity = field(repr=False)


@dataclass
class NativeCodexPricingOwner:
    """One owned app-server's checked startup authority and thread confirmations."""

    candidate: NativeCodexPricingCandidate = field(repr=False)
    process: _OwnedProcess = field(repr=False)
    _retired: bool = field(default=False, init=False, repr=False)

    def retire(self) -> None:
        """Fence new confirmations before asynchronous process teardown begins."""
        self._retired = True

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
        return NativeCodexThreadPricing(thread_id, self.candidate.identity)
