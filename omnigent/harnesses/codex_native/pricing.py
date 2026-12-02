"""Parent-owned pricing candidates for a native Codex model producer."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import shlex
import tomllib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID, uuid4

from omnigent.launch_pricing import LaunchPricingIdentity
from omnigent.util.json_types import JsonObject

if TYPE_CHECKING:
    from omnigent.onboarding.provider_config import ProviderEntry

_logger = logging.getLogger(__name__)

NATIVE_CODEX_FRESH_START_MATCHER = "^(startup|clear)$"
_ROTATION_ADMISSION_WAIT_S = 2.0

type NativeCodexPricingPublisher = Callable[[NativeCodexThreadPricing], Awaitable[str | None]]
type NativeCodexPricingPreparer = Callable[[str, NativeCodexPricingOwner], None]
type NativeCodexChildAdmitter = Callable[[str, str, str, Mapping[str, object]], bool]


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
    _snapshot_ready: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    _observed: bool = field(default=False, init=False, repr=False)
    _started: bool = field(default=False, init=False, repr=False)
    _baseline: NativeCodexUsageBaseline | None = field(default=None, init=False, repr=False)
    _initial_zero: bool = field(default=False, init=False, repr=False)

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
            total = usage.get("total") if isinstance(usage, dict) else None
            self._baseline = NativeCodexUsageBaseline.from_usage(total)
            self._initial_zero = isinstance(total, dict) and all(
                type(total.get(key)) is int and total[key] == 0
                for key in (
                    "totalTokens",
                    "inputTokens",
                    "cachedInputTokens",
                    "cacheWriteInputTokens",
                    "outputTokens",
                    "reasoningOutputTokens",
                )
            )
            self._snapshot_ready.set()
            self._ready.set()

    async def wait(self) -> NativeCodexUsageBaseline | None:
        """A missing optional snapshot leaves legacy accounting available."""
        try:
            async with asyncio.timeout(1.0):
                await self._ready.wait()
        except TimeoutError:
            return None
        return None if self._started else self._baseline

    async def wait_initial_zero(self) -> NativeCodexUsageBaseline | None:
        """An active first turn may prove zero, never a nonzero resume boundary."""
        try:
            async with asyncio.timeout(1.0):
                await self._snapshot_ready.wait()
        except TimeoutError:
            return None
        return self._baseline if self._initial_zero else None


@dataclass(frozen=True)
class NativeCodexThreadPricing:
    """Matched startup candidate and thread; use-time and durable usage proof remain."""

    thread_id: str
    identity: LaunchPricingIdentity = field(repr=False)
    usage_baseline: NativeCodexUsageBaseline | None = field(default=None, repr=False)
    invocation_id: str = field(default_factory=lambda: uuid4().hex, repr=False, compare=False)
    sequence: int = field(default=0, repr=False, compare=False)


@dataclass(frozen=True)
class NativeCodexSessionPricing:
    """A runner-admitted publisher fenced to one session lifetime."""

    session_id: str
    publish: NativeCodexPricingPublisher = field(repr=False)
    is_current: Callable[[], bool] = field(repr=False)


@dataclass(frozen=True)
class NativeCodexUsageContext:
    """An acknowledged context for one producer, thread and owning session."""

    session_id: str
    context_id: str
    binding: NativeCodexThreadPricing = field(repr=False)


@dataclass(frozen=True)
class NativeCodexUsageFrame:
    """Freeze a received frame's source and raw counters before buffering it."""

    owner: NativeCodexPricingOwner = field(repr=False)
    thread_id: str
    raw: NativeCodexUsageBaseline
    binding: NativeCodexThreadPricing | None = field(default=None, repr=False)
    context: NativeCodexUsageContext | None = field(default=None, repr=False)
    resume: NativeCodexResumeUsageCapture | None = field(default=None, repr=False)


class NativeCodexUsageEvent(dict[str, object]):
    """Keep parent-owned frame evidence outside the JSON notification fields."""

    def __init__(self, message: JsonObject, frame: NativeCodexUsageFrame) -> None:
        super().__init__(message)
        self.pricing_frame = frame


@dataclass(frozen=True)
class NativeCodexFreshStartHook:
    """The native registry's trusted, unchanged thread-start handler."""

    path: Path
    digest: bytes = field(repr=False)
    order: int
    event_name: Literal["sessionStart", "subagentStart"] = "sessionStart"

    @classmethod
    def capture(
        cls, path: Path, registration: Mapping[str, object], command: str
    ) -> NativeCodexFreshStartHook | None:
        event_name = registration.get("eventName")
        if event_name == "sessionStart":
            group_name, key_name = "SessionStart", "session_start"
            matcher = NATIVE_CODEX_FRESH_START_MATCHER
        elif event_name == "subagentStart":
            group_name, key_name = "SubagentStart", "subagent_start"
            matcher = None
        else:
            return None
        try:
            data = path.read_bytes()
            payload = json.loads(data)
            groups = payload["hooks"][group_name]
            handler = groups[0]["hooks"][0]
            if (
                not isinstance(handler, dict)
                or groups[0].get("matcher") != matcher
                or len(groups[0]["hooks"]) != 1
                or handler.get("type") != "command"
                or handler.get("command") != command
                or handler.get("async", False) is not False
            ):
                return None
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            return None
        order = registration.get("displayOrder")
        if (
            registration.get("key") != f"{path}:{key_name}:0:0"
            or registration.get("handlerType") != "command"
            or registration.get("sourcePath") != str(path)
            or registration.get("source") != "user"
            or registration.get("matcher") != matcher
            or registration.get("command") != command
            or registration.get("async") is not False
            or registration.get("enabled") is not True
            or registration.get("trustStatus") not in {"trusted", "managed"}
            or type(order) is not int
            or order < 0
        ):
            return None
        return cls(path, hashlib.sha256(data).digest(), order, event_name)

    def thread_from_event(self, message: Mapping[str, object]) -> str | None:
        status = {"hook/started": "running", "hook/completed": "completed"}.get(
            str(message.get("method"))
        )
        if status is None:
            return None
        params = message.get("params")
        run = params.get("run") if isinstance(params, dict) else None
        if not isinstance(params, dict) or not isinstance(run, dict):
            return None
        thread_id = params.get("threadId")
        prefix = "session-start" if self.event_name == "sessionStart" else "subagent-start"
        if (
            not isinstance(thread_id, str)
            or not thread_id
            or run.get("id") != f"{prefix}:{self.order}:{self.path}"
            or run.get("eventName") != self.event_name
            or run.get("handlerType") != "command"
            or run.get("executionMode") != "sync"
            or run.get("scope") != "thread"
            or run.get("sourcePath") != str(self.path)
            or run.get("source") != "user"
            or type(run.get("displayOrder")) is not int
            or run.get("displayOrder") != self.order
            or run.get("status") != status
        ):
            return None
        return thread_id if self.is_current() else None

    def is_current(self) -> bool:
        """The registered declaration must still be the one the native client trusted."""
        try:
            return hmac.compare_digest(
                hashlib.sha256(self.path.read_bytes()).digest(), self.digest
            )
        except OSError:
            return False


def _initial_child_history(value: object) -> bool:
    """A running startup hook may have recorded its first user input, never model work."""
    if not isinstance(value, list):
        return False
    if not value:
        return True
    if len(value) != 1 or not isinstance(value[0], dict):
        return False
    turn = value[0]
    items = turn.get("items")
    return (
        turn.get("status") == "inProgress"
        and isinstance(items, list)
        and all(isinstance(item, dict) and item.get("type") == "userMessage" for item in items)
    )


@dataclass
class NativeCodexPricingOwner:
    """One owned app-server's checked startup authority and thread confirmations."""

    candidate: NativeCodexPricingCandidate = field(repr=False)
    process: _OwnedProcess = field(repr=False)
    _retired: bool = field(default=False, init=False, repr=False)
    _baselines: dict[str, NativeCodexUsageBaseline | None] = field(
        default_factory=dict, init=False, repr=False
    )
    _confirmations: dict[str, NativeCodexThreadPricing] = field(
        default_factory=dict, init=False, repr=False
    )
    _confirmation_sequence: int = field(default=0, init=False, repr=False)
    _publication_claims: dict[str, tuple[str, int]] = field(
        default_factory=dict, init=False, repr=False
    )
    _initial_process: _OwnedProcess = field(init=False, repr=False)
    _initial_candidate: NativeCodexPricingCandidate = field(init=False, repr=False)
    _publisher: NativeCodexPricingPublisher | None = field(default=None, init=False, repr=False)
    _publisher_session: str | None = field(default=None, init=False, repr=False)
    _publisher_current: Callable[[], bool] | None = field(default=None, init=False, repr=False)
    _session_publishers: dict[str, NativeCodexSessionPricing] = field(
        default_factory=dict, init=False, repr=False
    )
    _thread_sessions: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _prepare_session: Callable[[str], NativeCodexSessionPricing | None] | None = field(
        default=None, init=False, repr=False
    )
    _admit_child: NativeCodexChildAdmitter | None = field(default=None, init=False, repr=False)
    _usage_contexts: dict[str, NativeCodexUsageContext] = field(
        default_factory=dict, init=False, repr=False
    )
    _usage_modes: dict[tuple[str, str], NativeCodexUsageContext | Literal["legacy"]] = field(
        default_factory=dict, init=False, repr=False
    )
    _resume_captures: dict[str, NativeCodexResumeUsageCapture] = field(
        default_factory=dict, init=False, repr=False
    )
    _primary_thread_id: str | None = field(default=None, init=False, repr=False)
    _primary_thread_ready: asyncio.Event = field(
        default_factory=asyncio.Event, init=False, repr=False
    )
    _initial_usage_capture: NativeCodexResumeUsageCapture | None = field(
        default=None, init=False, repr=False
    )
    _fresh_start_hook: NativeCodexFreshStartHook | None = field(
        default=None, init=False, repr=False
    )
    _child_start_hook: NativeCodexFreshStartHook | None = field(
        default=None, init=False, repr=False
    )
    _child_births: dict[str, bool] = field(default_factory=dict, init=False, repr=False)
    _starting_children: dict[str, NativeCodexFreshStartHook] = field(
        default_factory=dict, init=False, repr=False
    )
    _child_parents: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _child_admissions: dict[str, asyncio.Event] = field(
        default_factory=dict, init=False, repr=False
    )
    _observed_nonzero_threads: set[str] = field(default_factory=set, init=False, repr=False)
    _pending_rotation_thread_id: str | None = field(default=None, init=False, repr=False)
    _rotation_ready: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)

    def __post_init__(self) -> None:
        self._initial_process = self.process
        self._initial_candidate = self.candidate
        self._rotation_ready.set()

    def _live(self) -> bool:
        return (
            not self._retired
            and self.process is self._initial_process
            and self.candidate is self._initial_candidate
            and self.process.returncode is None
        )

    def retire(self) -> None:
        """Fence new confirmations before asynchronous process teardown begins."""
        self._retired = True
        self._confirmations.clear()
        self._publisher = None
        self._publisher_current = None
        self._session_publishers.clear()
        self._prepare_session = None
        self._admit_child = None
        self._starting_children.clear()
        for event in self._child_admissions.values():
            event.set()
        self._primary_thread_ready.set()
        self._pending_rotation_thread_id = None
        self._rotation_ready.set()

    def bind_primary_thread(self, thread_id: str) -> None:
        """The runner's original thread discovery fixes the only fresh probe target."""
        if self._live() and thread_id and self._primary_thread_id is None:
            self._primary_thread_id = thread_id
            if self._publisher_session is not None:
                self._thread_sessions.setdefault(thread_id, self._publisher_session)
            self._primary_thread_ready.set()

    def _publisher_live(self) -> bool:
        return (
            self._live()
            and self._publisher is not None
            and self._publisher_session is not None
            and self._publisher_current is not None
            and self._publisher_current()
        )

    async def begin_initial_usage(self) -> NativeCodexResumeUsageCapture | None:
        """Probe only the admitted original thread, without accepting hook-supplied IDs."""
        if not self._publisher_live():
            return None
        try:
            async with asyncio.timeout(1.0):
                await self._primary_thread_ready.wait()
        except TimeoutError:
            return None
        thread_id = self._primary_thread_id
        if (
            not self._publisher_live()
            or thread_id is None
            or thread_id in self._resume_captures
            or (self._publisher_session or "", thread_id) in self._usage_modes
        ):
            return None
        capture = self.begin_resume_usage(thread_id)
        self._initial_usage_capture = capture
        return capture

    def end_initial_usage(self, capture: NativeCodexResumeUsageCapture) -> None:
        """A failed or cancelled probe cannot adopt a later counter boundary."""
        if self._initial_usage_capture is capture:
            self._baselines.setdefault(capture.thread_id, None)
            self._initial_usage_capture = None

    def prepare_publisher(
        self,
        factory: Callable[[], NativeCodexPricingPublisher | None],
        *,
        session_id: str | None = None,
        is_current: Callable[[], bool] | None = None,
        prepare_session: Callable[[str], NativeCodexSessionPricing | None] | None = None,
        admit_child: NativeCodexChildAdmitter | None = None,
    ) -> None:
        """Reserve a publisher once for this process, including across reconnects."""
        if self._live() and self._publisher is None:
            publisher = factory()
            if publisher is not None:
                self._publisher = publisher
                self._publisher_session = session_id
                self._publisher_current = is_current
                self._prepare_session = prepare_session
                self._admit_child = admit_child
                if session_id is not None and is_current is not None:
                    self._session_publishers[session_id] = NativeCodexSessionPricing(
                        session_id, publisher, is_current
                    )
                    if self._primary_thread_id is not None:
                        self._thread_sessions.setdefault(self._primary_thread_id, session_id)

    def begin_rotation(self, thread_id: str) -> None:
        """Stage the owned native target before awaiting replacement-session creation."""
        if self._live() and thread_id and thread_id != self._primary_thread_id:
            self._pending_rotation_thread_id = thread_id
            self._rotation_ready.clear()

    async def wait_for_rotation(self) -> bool:
        """A model hook must not publish the previous session while admission is pending."""
        if self._pending_rotation_thread_id is not None:
            _logger.debug(
                "Native pricing waiting for session admission: thread=%s",
                self._pending_rotation_thread_id,
            )
        try:
            async with asyncio.timeout(_ROTATION_ADMISSION_WAIT_S):
                await self._rotation_ready.wait()
        except TimeoutError:
            return False
        return self._live() and self._pending_rotation_thread_id is None

    def prepare_thread_session(self, session_id: str, thread_id: str) -> bool:
        """Bind a separately admitted thread without moving the primary target."""
        if not self._live() or not session_id or not thread_id:
            return False
        existing = self._session_publishers.get(session_id)
        if existing is not None or thread_id in self._thread_sessions:
            return (
                existing is not None
                and self._thread_sessions.get(thread_id) == session_id
                and existing.is_current()
            )
        if (
            self._prepare_session is None
            or self._usage_modes.get((session_id, thread_id)) == "legacy"
        ):
            return False
        try:
            prepared = self._prepare_session(session_id)
        except (RuntimeError, TypeError, ValueError):
            _logger.warning("Native replacement pricing unavailable; retaining legacy accounting")
            return False
        if (
            prepared is None
            or prepared.session_id != session_id
            or not self._live()
            or not prepared.is_current()
        ):
            return False
        self._session_publishers[session_id] = prepared
        self._thread_sessions[thread_id] = session_id
        return True

    def admit_child_session(
        self,
        parent_session_id: str,
        child_session_id: str,
        thread_id: str,
        response: Mapping[str, object],
    ) -> bool:
        """Consume only the runner's original server-admission callback."""
        admitted = bool(
            self._live()
            and self._admit_child is not None
            and self._admit_child(parent_session_id, child_session_id, thread_id, response)
        )
        if admitted:
            self._child_admissions.setdefault(thread_id, asyncio.Event()).set()
        return admitted

    async def wait_for_child_session(self, thread_id: str) -> str | None:
        """A child model hook waits for its own server-admitted publisher."""
        if thread_id not in self._child_parents or not self._live():
            return None
        event = self._child_admissions.setdefault(thread_id, asyncio.Event())
        try:
            async with asyncio.timeout(_ROTATION_ADMISSION_WAIT_S):
                await event.wait()
        except TimeoutError:
            return None
        session_id = self._thread_sessions.get(thread_id)
        return (
            session_id
            if self._live()
            and session_id is not None
            and self._session_publisher_current(session_id)
            else None
        )

    def activate_rotated_session(self, session_id: str, thread_id: str) -> bool:
        """Select a replacement session without adopting a prior thread's counters."""
        if not self._live() or not session_id or not thread_id:
            return False
        if self._publisher_session == session_id and self._primary_thread_id == thread_id:
            return self._publisher_live()
        if (
            self._pending_rotation_thread_id not in {None, thread_id}
            or session_id in self._session_publishers
            or thread_id in self._thread_sessions
            or not self.prepare_thread_session(session_id, thread_id)
        ):
            return False
        prepared = self._session_publishers[session_id]
        self._publisher = prepared.publish
        self._publisher_session = session_id
        self._publisher_current = prepared.is_current
        self._primary_thread_id = thread_id
        self._primary_thread_ready.set()
        if self._pending_rotation_thread_id == thread_id:
            self._pending_rotation_thread_id = None
            self._rotation_ready.set()
        return True

    def _session_publisher_current(self, session_id: str) -> bool:
        prepared = self._session_publishers.get(session_id)
        if prepared is not None:
            return prepared.is_current()
        return (
            session_id == self._publisher_session
            and self._publisher_current is not None
            and self._publisher_current()
        )

    async def publish_thread(self, binding: NativeCodexThreadPricing) -> str | None:
        """Only the original live producer may use its session-bound publisher."""
        session_id = self._thread_sessions.get(binding.thread_id)
        if session_id is None:
            if len(self._session_publishers) > 1 or (
                self._primary_thread_id is not None
                and self._primary_thread_id != binding.thread_id
            ):
                return None
            session_id = self._publisher_session
        prepared = self._session_publishers.get(session_id) if session_id is not None else None
        publisher = prepared.publish if prepared is not None else self._publisher
        is_current = prepared.is_current if prepared is not None else self._publisher_current
        if (
            not self.is_current(binding)
            or binding.usage_baseline is None
            or publisher is None
            or self._usage_modes.get((session_id or "", binding.thread_id)) == "legacy"
        ):
            return None
        if session_id is not None:
            self._thread_sessions.setdefault(binding.thread_id, session_id)
        try:
            context_id = await publisher(binding)
        except (RuntimeError, TypeError, ValueError):
            _logger.warning("Native launch pricing unavailable; retaining legacy accounting")
            return None
        if not self.is_current(binding) or (is_current is not None and not is_current()):
            return None
        if session_id is not None:
            if self._usage_modes.get((session_id, binding.thread_id)) == "legacy":
                return None
            claim = self._publication_claims.get(binding.invocation_id)
            try:
                valid_context = context_id is not None and UUID(context_id).hex == context_id
            except (AttributeError, TypeError, ValueError):
                valid_context = False
            if (
                valid_context
                and context_id is not None
                and claim is not None
                and claim[0] == session_id
            ):
                self._usage_contexts.setdefault(
                    binding.invocation_id, NativeCodexUsageContext(session_id, context_id, binding)
                )
        return context_id

    def observe_usage(self, message: JsonObject) -> NativeCodexUsageFrame | None:
        """Witness only complete counters received from this live, original process."""
        if not self._live() or message.get("method") != "thread/tokenUsage/updated":
            return None
        params = message.get("params")
        if not isinstance(params, dict):
            return None
        thread_id = params.get("threadId")
        usage = params.get("tokenUsage")
        raw = NativeCodexUsageBaseline.from_usage(
            usage.get("total") if isinstance(usage, dict) else None
        )
        if not isinstance(thread_id, str) or not thread_id or raw is None:
            return None
        if any(raw.as_report().values()):
            self._observed_nonzero_threads.add(thread_id)
        binding = self._confirmations.get(thread_id)
        context = self._usage_contexts.get(binding.invocation_id) if binding is not None else None
        if context is not None and not self._session_publisher_current(context.session_id):
            context = None
        return NativeCodexUsageFrame(
            self, thread_id, raw, binding, context, self._resume_captures.get(thread_id)
        )

    def usage_context_for_frame(
        self, session_id: str, thread_id: str, frame: NativeCodexUsageFrame | None
    ) -> NativeCodexUsageContext | Literal["legacy"] | None:
        """An attempted legacy write permanently prevents adoption of its original baseline."""
        key = (session_id, thread_id)
        mode = self._usage_modes.get(key)
        if mode == "legacy":
            return mode
        context = None
        if frame is not None and frame.owner is self and frame.thread_id == thread_id:
            context = frame.context
            if context is None and self._live() and self._session_publisher_current(session_id):
                binding = self._confirmations.get(thread_id)
                if binding is not None and (
                    frame.binding is binding
                    or (
                        frame.resume is not None
                        and self._resume_captures.get(thread_id) is frame.resume
                        and frame.raw == binding.usage_baseline
                    )
                ):
                    context = self._usage_contexts.get(binding.invocation_id)
            if context is not None and (
                context.session_id != session_id
                or context.binding.thread_id != thread_id
                or self._usage_contexts.get(context.binding.invocation_id) is not context
            ):
                context = None
        if isinstance(mode, NativeCodexUsageContext):
            return mode if context is mode else None
        if context is not None:
            self._usage_modes[key] = context
            return context
        if any(
            context.session_id == session_id and context.binding.thread_id == thread_id
            for context in self._usage_contexts.values()
        ):
            return None
        if (
            self._live()
            and self._session_publisher_current(session_id)
            and self._thread_sessions.get(thread_id) == session_id
            and frame is not None
            and frame.owner is self
            and frame.thread_id == thread_id
            and frame.raw == NativeCodexUsageBaseline(0, 0, 0)
            and (
                thread_id not in self._baselines
                or self._initial_usage_capture is not None
                or self._baselines[thread_id] == frame.raw
            )
        ):
            return None
        self._usage_modes[key] = "legacy"
        return "legacy"

    def note_fresh_thread(self, thread_id: str) -> None:
        """Only a controlled fresh launch proves zero, never an unrecognized resume."""
        if self._live() and thread_id:
            self._baselines.setdefault(thread_id, NativeCodexUsageBaseline(0, 0, 0))

    def observe_fresh_start(self, message: JsonObject) -> None:
        """Native matcher selection proves creation; hook HTTP input supplies no authority."""
        if self._live() and self._admit_child is not None:
            self._observe_child_start(message)
        if self._live() and self._fresh_start_hook is not None:
            thread_id = self._fresh_start_hook.thread_from_event(message)
            if (
                thread_id is not None
                and thread_id not in self._baselines
                and thread_id not in self._observed_nonzero_threads
                and not any(key[1] == thread_id for key in self._usage_modes)
            ):
                self.note_fresh_thread(thread_id)
                _logger.debug(
                    "Native clear pricing witness: observed creation for thread=%s", thread_id
                )

    def _observe_child_start(self, message: JsonObject) -> None:
        from omnigent.harnesses.codex_native.forwarder import (
            _parent_thread_id_from_started_event,
        )

        if message.get("method") == "thread/started":
            params = message.get("params")
            thread = params.get("thread") if isinstance(params, dict) else None
            parent_thread_id = _parent_thread_id_from_started_event(message)
            parent_id = self._thread_sessions.get(parent_thread_id or "")
            if (
                not isinstance(thread, dict)
                or parent_id is None
                or not self._session_publisher_current(parent_id)
            ):
                return
            thread_id = thread.get("id")
            if (
                isinstance(thread_id, str)
                and thread_id
                and thread_id != parent_thread_id
                and self._matches_thread(thread_id, {"result": {"thread": thread}})
            ):
                self._child_parents.setdefault(thread_id, parent_id)
                self._child_births.setdefault(
                    thread_id,
                    "forkedFromId" in thread
                    and thread["forkedFromId"] is None
                    and thread.get("turns") == []
                    and thread.get("status") == {"type": "idle"},
                )
            return
        thread_id = (
            self._child_start_hook.thread_from_event(message)
            if self._child_start_hook is not None
            else None
        )
        if thread_id is not None and self._child_start_hook is not None:
            if message.get("method") == "hook/started":
                self._starting_children.setdefault(thread_id, self._child_start_hook)
            else:
                self._starting_children.pop(thread_id, None)
        if (
            thread_id is not None
            and self._child_births.get(thread_id) is True
            and self._session_publisher_current(self._child_parents[thread_id])
            and thread_id not in self._baselines
            and thread_id not in self._observed_nonzero_threads
            and not any(key[1] == thread_id for key in self._usage_modes)
        ):
            self.note_fresh_thread(thread_id)
            _logger.debug(
                "Native child pricing witness: observed fresh creation for thread=%s", thread_id
            )

    def finish_child_preparation(
        self, thread_id: str, response: Mapping[str, object] | None
    ) -> None:
        """Confirm native startup metadata while the owned creation hook still runs."""
        from omnigent.harnesses.codex_native.forwarder import _codex_thread_spawn_parent

        witness = self._starting_children.get(thread_id)
        if witness is None or thread_id in self._baselines:
            return
        self._baselines[thread_id] = None
        if (
            not self._live()
            or witness is not self._child_start_hook
            or not witness.is_current()
            or response is None
            or not self._matches_thread(thread_id, response)
            or thread_id in self._observed_nonzero_threads
            or any(key[1] == thread_id for key in self._usage_modes)
        ):
            return
        result = response.get("result")
        thread = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(thread, dict):
            return
        parent_thread_id = _codex_thread_spawn_parent(thread)
        parent_id = self._thread_sessions.get(parent_thread_id or "")
        child_id = self._thread_sessions.get(thread_id)
        status = thread.get("status")
        if (
            parent_id is None
            or thread_id == parent_thread_id
            or not self._session_publisher_current(parent_id)
            or (child_id is not None and not self._session_publisher_current(child_id))
            or self._child_parents.get(thread_id, parent_id) != parent_id
            or "forkedFromId" not in thread
            or thread["forkedFromId"] is not None
            or not isinstance(status, dict)
            or status.get("type") not in {"idle", "active"}
            or not _initial_child_history(thread.get("turns"))
        ):
            return
        self._child_parents[thread_id] = parent_id
        self._baselines[thread_id] = NativeCodexUsageBaseline(0, 0, 0)
        _logger.debug("Native child pricing witness: prepared startup for thread=%s", thread_id)

    def begin_resume_usage(self, thread_id: str) -> NativeCodexResumeUsageCapture | None:
        """Retain the first boundary across later subscriptions to the same producer."""
        if not self._live() or not thread_id or thread_id in self._baselines:
            return None
        capture = NativeCodexResumeUsageCapture(thread_id, self.process, self.candidate)
        self._resume_captures[thread_id] = capture
        return capture

    def finish_resume_usage(
        self,
        capture: NativeCodexResumeUsageCapture,
        baseline: NativeCodexUsageBaseline | None,
    ) -> None:
        """Late replies from an old process cannot seed its replacement's counters."""
        if (
            self._live()
            and self.process is capture.process
            and self.candidate is capture.candidate
            and self.process.returncode is None
        ):
            self._baselines.setdefault(capture.thread_id, baseline)

    def _matches_thread(self, thread_id: str, response: Mapping[str, object]) -> bool:
        if not self._live() or not thread_id:
            return False
        result = response.get("result")
        if not isinstance(result, dict) or "error" in response:
            return False
        thread = result.get("thread")
        if not isinstance(thread, dict) or thread.get("id") != thread_id:
            return False
        providers = [
            value["modelProvider"] for value in (result, thread) if "modelProvider" in value
        ]
        return bool(providers) and all(value == self.candidate.provider_id for value in providers)

    def is_current(self, binding: NativeCodexThreadPricing) -> bool:
        """A copied receipt or another producer cannot authorize publication."""
        return self._live() and self._confirmations.get(binding.thread_id) is binding

    def claim_publication(
        self, binding: NativeCodexThreadPricing, session_id: str, process_sequence: int
    ) -> bool:
        """A surviving receipt cannot acquire another session or process-order slot."""
        if (
            not self.is_current(binding)
            or not session_id
            or self._thread_sessions.get(binding.thread_id, session_id) != session_id
        ):
            return False
        claim = (session_id, process_sequence)
        return self._publication_claims.setdefault(binding.invocation_id, claim) == claim

    def confirm_thread(
        self, thread_id: str, response: Mapping[str, object]
    ) -> NativeCodexThreadPricing | None:
        """Retain one receipt while the thread, producer and initial counters still match."""
        if not self._matches_thread(thread_id, response):
            previous = self._confirmations.pop(thread_id, None)
            if previous is not None and previous.usage_baseline is not None:
                self._baselines[thread_id] = None
            return None
        baseline = self._baselines.get(thread_id)
        previous = self._confirmations.get(thread_id)
        if previous is not None and previous.usage_baseline == baseline:
            return previous
        sequence = 0
        if self._confirmation_sequence < 2**32 - 1:
            self._confirmation_sequence += 1
            sequence = self._confirmation_sequence
        binding = NativeCodexThreadPricing(
            thread_id, self.candidate.identity, baseline, sequence=sequence
        )
        self._confirmations[thread_id] = binding
        return binding
