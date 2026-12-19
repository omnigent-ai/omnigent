"""Per-AP-process registry of conversation-scoped tmux terminals.

Replaces the legacy OSC 633 / pexpect ``TerminalManagerRegistry``
documented in ``designs/PERSISTENT_TERMINAL_RESEARCH.md``. The legacy
class kept ``dict[conv_id, TerminalManager]`` where ``TerminalManager``
owned ``Shell`` (pexpect-based) instances keyed by ``shell_name``.

Per ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §4.2, this rewrite swaps to:

- One terminal abstraction (``inner.terminal.TerminalInstance``) for
  the whole project — tmux-based.
- Three-level keying: ``(conversation_id, terminal_name, session_key)``.
  Multiple session keys per terminal name allow independent tmux
  sessions of the same configured terminal (e.g. ``bash:s1`` and
  ``bash:s2`` running in parallel).
- No idle reaper: terminals are explicit-launch only and the LLM is
  expected to ``sys_terminal_close`` when done. Omnigent shutdown still
  closes everything; per-conversation cleanup runs from the workflow's
  finally block.

The registry is constructed once at Omnigent startup
(``omnigent.runtime._globals.init``) and accessed via
``omnigent.runtime.get_terminal_registry()`` from tools and the
workflow.

**Locking.** A ``threading.Lock`` (not ``asyncio.Lock``) protects the
map. Tool invocations run on background threads via
``asyncio.to_thread`` (see ``runtime/workflow.py:1787``); each thread
spins up its own ``asyncio.run`` loop to drive the registry's async
methods. An ``asyncio.Lock`` would be bound to whichever loop created
it and would silently fail to synchronize concurrent invocations from
different threads. The threading lock is held only for short map
mutations (no tmux I/O underneath); slow tmux subprocess calls happen
outside the lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from urllib.parse import quote

from omnigent.debug_logging import StageTimings, debug_event
from omnigent.inner._subprocess_lifecycle import await_cleanup_task
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
from omnigent.inner.os_env import OSEnvironment
from omnigent.inner.sandbox import _default_sandbox_for_platform
from omnigent.inner.terminal import (
    TerminalInstance,
    build_terminal_os_env_spec,
    create_terminal_instance,
)
from omnigent.terminals.program_notifications import (
    NotificationSource,
    ProgramNotificationForwarder,
)

logger = logging.getLogger(__name__)

# Per-instance close timeout. Bounds the cleanup window so a wedged
# tmux session can't block Omnigent shutdown or workflow finalization
# indefinitely. 5s mirrors the legacy ``_RELEASE_GRACE_S`` in
# ``runtime/harnesses/process_manager.py`` — long enough for a
# well-behaved tmux to flush and exit, short enough that cleanup
# doesn't stall.
_CLOSE_TIMEOUT_S = 5.0


def conversation_link_for_id(
    conversation_id: str,
    *,
    base_url: str | None = None,
) -> str:
    """
    Build the web UI link for a conversation.

    :param conversation_id: Conversation/session id, e.g.
        ``"conv_abc123"``.
    :param base_url: Optional Omnigent server base URL, e.g.
        ``"http://127.0.0.1:6767"``. When provided, the returned
        link is absolute.
    :returns: Web UI link, e.g. ``"/c/conv_abc123"`` or
        ``"http://127.0.0.1:6767/c/conv_abc123"``.
    """
    if base_url is None or not base_url.strip():
        return f"/c/{quote(conversation_id, safe='')}"
    # Delegate to the shared builder so workspace-hosted servers get the
    # API→UI mount swap (``/api/2.0/omnigent`` → ``/omnigent``) and the
    # ``?o=<org>`` selector — keeping the terminal status-bar link in
    # lockstep with the CLI's ``Web UI:`` link instead of pointing at the
    # JSON API mount.
    from omnigent.conversation_browser import conversation_url

    return conversation_url(base_url.strip(), conversation_id)


@dataclass(frozen=True)
class TerminalListEntry:
    """One entry returned by :meth:`TerminalRegistry.list_for_conversation`.

    :param terminal_name: The terminal's spec name, e.g. ``"bash"``.
    :param session_key: The per-launch session key, e.g. ``"s1"``.
    :param instance: The live :class:`TerminalInstance`. Callers can
        read ``.running``, ``.command``, ``.socket_path``, etc., or
        invoke ``send`` / ``read`` directly when wrapping in tools.
    """

    terminal_name: str
    session_key: str
    instance: TerminalInstance


class TerminalExitedDuringLaunch(RuntimeError):
    """Retain a dead launch's captured evidence after its private server is closed."""

    def __init__(self, instance: TerminalInstance) -> None:
        self.instance = instance
        super().__init__(
            f"terminal {instance.name}:{instance.session_key} exited before it became available "
            f"(exit status {instance.last_exit_status()})"
        )


@dataclass(frozen=True)
class _UnregisteredCleanup:
    """How closing a never-registered instance ended."""

    outcome: str
    error_type: str | None
    caller_cancelled: bool


async def _close_unregistered_instance(instance: TerminalInstance) -> _UnregisteredCleanup:
    """Close an instance that never reached the registry, within two ``_CLOSE_TIMEOUT_S`` windows.

    Keeps closing while the caller is being cancelled, so the tmux server and
    private directory are not orphaned; ``caller_cancelled`` reports that cancellation.
    The first window covers the close itself, the second the grace after cancelling it.
    """
    close_task = asyncio.ensure_future(instance.close())
    current = asyncio.current_task()
    cancel_requests = current.cancelling() if current is not None else 0
    caller_cancelled = False
    timed_out = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CLOSE_TIMEOUT_S
    while not close_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(close_task), timeout=deadline - loop.time())
        except TimeoutError:
            if close_task.done() or timed_out:
                break
            # Cancel the close as ``asyncio.wait_for`` would, but wait only one more window for it.
            timed_out = True
            close_task.cancel()
            deadline = loop.time() + _CLOSE_TIMEOUT_S
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > cancel_requests:
                cancel_requests = current.cancelling()
                caller_cancelled = True
            # Otherwise ``close()`` itself ended cancelled and the loop exits.
        except Exception:  # noqa: BLE001 — the failure is read back from the task below
            break
    if not close_task.done():
        # A loop that closed with a pending close never runs its done callbacks.
        _ABANDONED_CLOSES.difference_update(
            {task for task in _ABANDONED_CLOSES if task.get_loop().is_closed()}
        )
        _ABANDONED_CLOSES.add(close_task)
        close_task.add_done_callback(_ABANDONED_CLOSES.discard)
        close_task.add_done_callback(partial(_log_abandoned_close, instance.diagnostic_id))
        return _UnregisteredCleanup("timed_out", "TimeoutError", caller_cancelled)
    if close_task.cancelled():
        if timed_out:
            return _UnregisteredCleanup("timed_out", "TimeoutError", caller_cancelled)
        return _UnregisteredCleanup("cancelled", "CancelledError", caller_cancelled)
    cleanup_exc = close_task.exception()
    if cleanup_exc is not None:
        return _UnregisteredCleanup("error", type(cleanup_exc).__name__, caller_cancelled)
    return _UnregisteredCleanup("closed", None, caller_cancelled)


# Closes that outlived their grace window; the event loop only holds tasks weakly.
_ABANDONED_CLOSES: set[asyncio.Future[None]] = set()


def _log_abandoned_close(instance_id: str, task: asyncio.Future[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning(
            "Abandoned terminal close for instance %s finished with %s",
            instance_id,
            type(task.exception()).__name__,
        )


class TerminalRegistry:
    """The single registry of per-conversation tmux terminal instances.

    All public methods take ``conversation_id`` as the first
    positional argument. State is keyed on the (conversation_id,
    terminal_name, session_key) tuple so distinct conversations can't
    see each other's terminals and the same terminal name can spawn
    multiple sessions in parallel.

    :class:`TerminalInstance` itself maintains a per-instance lock for
    serializing its own tmux ops; the registry lock is purely for
    map-level consistency.
    """

    def __init__(self, *, conversation_link_base_url: str | None = None) -> None:
        """
        Construct an empty registry.

        :param conversation_link_base_url: Optional Omnigent server base URL
            for terminal status links, e.g. ``"http://127.0.0.1:6767"``.
            ``None`` keeps links relative.
        """
        self._conversation_link_base_url = conversation_link_base_url
        # Two-level dict: conversation_id -> (name, key) -> instance.
        # Per-conversation maps make ``cleanup_conversation`` cheap
        # (one pop) and ``list_for_conversation`` direct.
        self._by_conversation: dict[str, dict[tuple[str, str], TerminalInstance]] = {}
        # Per-instance locks keyed by the full (conv_id, name, session_key)
        # triple. Created at launch, removed at close /
        # cleanup_conversation. Sender / reader / closer tools acquire
        # this around the ``asyncio.run(instance.X())`` call to serialize
        # tmux subprocess invocations on the same instance — without it,
        # two concurrent ``sys_terminal_send`` calls can interleave their
        # per-keystroke tmux commands (a ``send(text=X, keys="Enter")``
        # decomposes to ~2 subprocess calls with a 50ms ``asyncio.sleep``
        # between them — plenty of room for another send to slip in).
        # See ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §9.1.
        self._instance_locks: dict[tuple[str, str, str], threading.Lock] = {}
        # Threading lock — see module docstring for the rationale.
        # Protects both ``_by_conversation`` and ``_instance_locks``.
        self._lock = threading.Lock()
        self.environment_resolver: Callable[[str, OSEnvSpec], OSEnvironment] | None = None
        self.model_access_resolver: (
            Callable[[str, Path], Awaitable[ClaudeModelAccess | None]] | None
        ) = None
        # Forwards notifications from terminals launched with
        # ``program_notifications``; the runner installs it.
        self.notification_forwarder: ProgramNotificationForwarder | None = None

    def conversation_link_for_id(self, conversation_id: str) -> str:
        """
        Build a status-bar conversation link using this registry's base URL.

        :param conversation_id: Conversation/session id, e.g.
            ``"conv_abc123"``.
        :returns: Web UI link, e.g. ``"/c/conv_abc123"`` or
            ``"http://127.0.0.1:6767/c/conv_abc123"``.
        """
        return conversation_link_for_id(
            conversation_id,
            base_url=self._conversation_link_base_url,
        )

    async def launch(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        *,
        parent_os_env: OSEnvSpec | None = None,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        program_status_app: str | None = None,
        program_notifications: bool = False,
        prepare_terminal: Callable[[TerminalInstance], Awaitable[None]] | None = None,
        model_access_factory: Callable[[], ClaudeModelAccess | None] | None = None,
    ) -> TerminalInstance:
        """Launch a terminal session, or return the existing one.

        If the (conversation_id, terminal_name, session_key) triple
        already maps to a running instance, that instance is returned
        without spawning a new tmux session — matches the legacy
        Session ``_terminal_launch`` "already_running" semantics. The
        caller (the ``sys_terminal_launch`` tool) reports the result
        with the correct status by inspecting whether a new instance
        was created.

        :param program_status_app: Opt-in runtime PTY relay application identity.
        :param program_notifications: Whether the pane's OSC 9 / OSC 777
            notifications are forwarded through :attr:`notification_forwarder`.
        :param prepare_terminal: Framework preparation after filesystem creation,
            once per new instance, before its process starts.
        :param conversation_id: The owning conversation id, e.g.
            ``"conv_abc123"``.
        :param terminal_name: The terminal's spec name from
            ``AgentSpec.terminals``, e.g. ``"bash"``.
        :param session_key: The per-launch session key, e.g.
            ``"s1"``. Free-form; different keys give independent
            tmux sessions of the same terminal.
        :param spec: The :class:`TerminalEnvSpec` for *terminal_name*.
            Caller looks this up from ``AgentSpec.terminals`` before
            calling.
        :param parent_os_env: The agent's primary
            :class:`OSEnvSpec`. Used by
            :func:`inner.terminal.create_terminal_instance` to
            resolve the terminal's effective os_env when the
            terminal spec doesn't declare one of its own.
        :param cwd_override: Optional cwd override, already vetted
            by the caller against the terminal spec's
            ``allow_cwd_override`` flag.
        :param sandbox_override: Optional sandbox override, already
            vetted against ``allow_sandbox_override``.
        :returns: The (possibly newly created) :class:`TerminalInstance`.
        :raises RuntimeError: If tmux isn't on PATH or the launch
            fails. Inner code surfaces a clear error; the caller
            tool wraps in a JSON error envelope.
        """
        key = (terminal_name, session_key)
        with self._lock:
            existing = self._by_conversation.get(conversation_id, {}).get(key)
        if existing is not None and existing.running:
            if await existing.is_alive():
                return existing
            await self.close(conversation_id, terminal_name, session_key, expected=existing)
        elif existing is not None:
            await self.close(conversation_id, terminal_name, session_key, expected=existing)

        # Lock-free section: ``create_terminal_instance`` and
        # ``launch`` may take real time (tmux spawn). Holding the
        # registry lock across them would serialize all conversations'
        # terminal spawns globally. Instead we re-check after the
        # spawn completes.
        timings = StageTimings()
        environment_spec = build_terminal_os_env_spec(
            spec,
            parent_os_env_spec=parent_os_env,
            cwd_override=cwd_override,
            sandbox_override=sandbox_override,
        )
        model_access = None
        if environment_spec.sandbox is None or environment_spec.sandbox.type != "none":
            if self.model_access_resolver is not None:
                model_access = await self.model_access_resolver(
                    conversation_id, Path(environment_spec.cwd or ".").resolve(strict=False)
                )
            elif model_access_factory is not None:
                model_access = await asyncio.to_thread(model_access_factory)
        if model_access is not None and environment_spec.sandbox is None:
            # Only SDK-owned terminals inherit implicit process containment.
            environment_spec.sandbox = _default_sandbox_for_platform()
            spec = replace(spec, os_env=environment_spec)
            # The effective environment already contains the cwd override.
            cwd_override = None
        timings.mark("model_access")
        parent_environment = None
        if environment_spec.sandbox is not None and any(
            p.copy_on_write for p in environment_spec.sandbox.write_path_specs
        ):
            if self.environment_resolver is None:
                raise RuntimeError("copy_on_write terminals require a session resource registry")
            environment_task = asyncio.create_task(
                asyncio.to_thread(
                    self.environment_resolver,
                    conversation_id,
                    parent_os_env or environment_spec,
                )
            )
            try:
                parent_environment = await asyncio.shield(environment_task)
            except BaseException:
                with contextlib.suppress(BaseException):
                    await await_cleanup_task(environment_task)
                raise
        timings.mark("environment")
        shared_environment_args = (
            {"parent_environment": parent_environment} if parent_environment else {}
        )
        build_task = asyncio.create_task(
            asyncio.to_thread(
                create_terminal_instance,
                terminal_name,
                session_key,
                spec,
                parent_os_env_spec=parent_os_env,
                **shared_environment_args,
                cwd_override=cwd_override,
                sandbox_override=sandbox_override,
                conversation_link=self.conversation_link_for_id(conversation_id),
                model_access=model_access,
            )
        )
        try:
            created = await asyncio.shield(build_task)
        except BaseException:
            with contextlib.suppress(BaseException):
                await await_cleanup_task(build_task)
            if build_task.done() and not build_task.cancelled() and build_task.exception() is None:
                await _close_unregistered_instance(build_task.result().instance)
            raise
        timings.mark("create")
        stage = "terminal_model_access"
        try:
            created.instance.program_status_app = program_status_app
            created.instance.program_notifications = program_notifications
            created.instance.lifecycle_trace.transfer_session(conversation_id)
            policy = created.instance.sandbox_policy
            if policy is not None and policy.active:
                created.instance.model_access = model_access
                if created.instance.model_access is not None:
                    try:
                        protection_task = asyncio.create_task(
                            asyncio.to_thread(
                                created.instance.model_access.protect_sources, policy, created.cwd
                            )
                        )
                        try:
                            created.instance.sandbox_policy = await asyncio.shield(protection_task)
                        except BaseException:
                            with contextlib.suppress(BaseException):
                                await await_cleanup_task(protection_task)
                            raise
                    except ValueError as exc:
                        raise RuntimeError(f"terminal model access rejected: {exc}") from exc
            timings.mark("protect_sources")
            if prepare_terminal is not None:
                stage = "terminal_prepare"
                await prepare_terminal(created.instance)
                timings.mark("prepare")
            stage = "terminal_spawn"
            await created.instance.launch(cwd=created.cwd)
            timings.mark("spawn")
            stage = "terminal_liveness"
            if not await created.instance.is_alive():
                created.instance.lifecycle_trace.note_exit()
                raise TerminalExitedDuringLaunch(created.instance)
            timings.mark("liveness")
        except (Exception, asyncio.CancelledError) as exc:
            # Until registration, no shutdown sweep can discover this instance.
            cleanup = await _close_unregistered_instance(created.instance)
            cancelled = isinstance(exc, asyncio.CancelledError)
            logger.log(
                logging.INFO if cancelled and cleanup.outcome == "closed" else logging.WARNING,
                "Terminal launch failed during %s; cleanup=%s",
                stage,
                cleanup.outcome,
                extra=debug_event(
                    "terminal_launch_failed",
                    session_id=conversation_id,
                    terminal_name=terminal_name,
                    terminal_key=session_key,
                    terminal_instance_id=created.instance.diagnostic_id,
                    terminal_launch_id=created.instance.lifecycle_trace.launch_id,
                    launch_stage=stage,
                    launch_outcome="cancelled" if cancelled else "error",
                    exception_type=type(exc).__name__,
                    native_launch_os_errno=exc.errno if isinstance(exc, OSError) else None,
                    launch_cleanup_outcome=cleanup.outcome,
                    cleanup_error_type=cleanup.error_type,
                    cancelled_during_cleanup=cleanup.caller_cancelled,
                ),
            )
            if cleanup.caller_cancelled and not cancelled:
                # The caller cancelled us while cleanup ran; cancellation wins.
                raise asyncio.CancelledError() from exc
            raise

        # Stage split of this launch, to find which step a slow one spends its time in.
        logger.info(
            "Terminal launched",
            extra=debug_event(
                "terminal_launched",
                session_id=conversation_id,
                terminal_name=terminal_name,
                terminal_key=session_key,
                terminal_instance_id=created.instance.diagnostic_id,
                tmux_exec_ms=created.instance.tmux_exec_ms,
                **timings.attributes(),
            ),
        )
        with self._lock:
            slot = self._by_conversation.setdefault(conversation_id, {})
            # Re-check: another concurrent launch for the same key may
            # have raced ours. Take the second-arrival policy: close
            # ours and return the racer's. Avoids two live tmux
            # sessions for the same key.
            racer = slot.get(key)
            if racer is not None and racer.running:
                # Close ours outside the lock; racer wins.
                instance_to_close: TerminalInstance | None = created.instance
                winning_instance = racer
            else:
                slot[key] = created.instance
                instance_to_close = None
                winning_instance = created.instance
                # Allocate a per-instance lock alongside the
                # registration. Tools fetch it via
                # :meth:`get_instance_lock` to serialize concurrent
                # tmux ops on this instance.
                self._instance_locks[(conversation_id, terminal_name, session_key)] = (
                    threading.Lock()
                )

        if instance_to_close is not None:
            try:
                await asyncio.wait_for(instance_to_close.close(), timeout=_CLOSE_TIMEOUT_S)
            except TimeoutError:
                logger.warning(
                    "Race-loser terminal close timed out for %s:%s in conv %s",
                    terminal_name,
                    session_key,
                    conversation_id,
                )
        else:
            spool = created.instance.notification_spool
            forwarder = self.notification_forwarder
            if spool is not None and forwarder is not None:
                forwarder.watch(
                    NotificationSource(conversation_id, terminal_name, session_key), spool
                )
        return winning_instance

    def get_instance_lock(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
    ) -> threading.Lock | None:
        """Return the per-instance lock for a registered terminal.

        Used by the ``sys_terminal_send`` / ``read`` / ``close``
        tools to serialize tmux subprocess invocations against the
        same instance. The lock exists from registration (in
        :meth:`launch`) until the instance is closed (in
        :meth:`close` or :meth:`cleanup_conversation`).

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key from launch.
        :returns: A :class:`threading.Lock` to acquire around
            per-instance ops, or ``None`` if the instance was
            never registered (or has been closed). Callers should
            handle ``None`` by surfacing a "not running" error to
            the LLM rather than skipping the lock — the
            instance-not-found path means the operation can't
            proceed at all.
        """
        with self._lock:
            return self._instance_locks.get((conversation_id, terminal_name, session_key))

    def publish_if_registered(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
        publish: Callable[[], None],
    ) -> bool:
        """Run *publish* only while *instance* still occupies its key.

        The check and the call share the registry lock, so a :meth:`launch`
        that registers a successor or a :meth:`close` that retires *instance*
        cannot interleave between them: a retired pane never advertises over
        its replacement. *publish* must stay brief (a small file write); tmux
        subprocess calls do not belong here.

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key from launch.
        :param instance: The instance the caller observed at that key.
        :param publish: Zero-argument callable that performs the publication.
        :returns: ``True`` when *publish* ran, ``False`` when the key is now
            held by another instance or by none.
        """
        with self._lock:
            slot = self._by_conversation.get(conversation_id, {})
            if slot.get((terminal_name, session_key)) is not instance:
                return False
            publish()
            return True

    def get(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
    ) -> TerminalInstance | None:
        """Look up a registered instance.

        Sync because it doesn't touch tmux — just reads the map.
        Returns ``None`` if no instance was ever launched for this
        triple, or if it was already closed.

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key from launch.
        :returns: The :class:`TerminalInstance` or ``None``.
        """
        with self._lock:
            return self._by_conversation.get(conversation_id, {}).get((terminal_name, session_key))

    def list_for_conversation(
        self,
        conversation_id: str,
    ) -> list[TerminalListEntry]:
        """Return all terminals owned by *conversation_id*.

        Snapshot semantics — the list reflects state at call time.
        Sync because it just reads the map. The caller (the
        ``sys_terminal_list`` tool) can inspect each
        ``TerminalListEntry.instance.running`` to filter alive vs
        defunct.

        :param conversation_id: Owning conversation id.
        :returns: List of :class:`TerminalListEntry`. Empty list when
            the conversation has no terminals.
        """
        with self._lock:
            slot = dict(self._by_conversation.get(conversation_id, {}))
        return [
            TerminalListEntry(
                terminal_name=name,
                session_key=key,
                instance=instance,
            )
            for (name, key), instance in slot.items()
        ]

    def native_panes(self) -> list[tuple[str, str, Path]]:
        """Return live native-harness CLI panes as ``(conversation_id, name, socket_path)``.

        A "native pane" is a terminal whose name is a native harness short name
        (``claude`` / ``codex`` / ``cursor`` / ...) with session key ``"main"``.
        This is a cheap NAME pre-filter for the native idle reaper
        (:mod:`omnigent.terminals.pane_reaper`); the reaper's wiring additionally
        confirms the resource ROLE is a native harness before reaping, so a user
        terminal that merely shares the name is never reclaimed. Snapshot
        semantics; sync (map read only, no tmux I/O).

        :returns: ``(conversation_id, terminal_name, tmux_socket_path)`` per live
            name-matching native pane.
        """
        from omnigent.terminals.pane_reaper import NATIVE_PANE_TERMINAL_NAMES

        out: list[tuple[str, str, Path]] = []
        with self._lock:
            for conv_id, slot in self._by_conversation.items():
                for (name, key), instance in slot.items():
                    if key == "main" and name in NATIVE_PANE_TERMINAL_NAMES:
                        out.append((conv_id, name, instance.socket_path))
        return out

    def transfer(
        self,
        source_conversation_id: str,
        target_conversation_id: str,
        terminal_name: str,
        session_key: str,
    ) -> bool:
        """Move one terminal registry entry without closing tmux.

        This is used by native Claude ``/clear`` rotation: the Claude
        process and tmux pane keep running, but the Omnigent session that owns
        the terminal resource changes. No tmux I/O occurs in this method.

        :param source_conversation_id: Current owning conversation id,
            e.g. ``"conv_old"``.
        :param target_conversation_id: New owning conversation id,
            e.g. ``"conv_new"``.
        :param terminal_name: Terminal spec name, e.g. ``"claude"``.
        :param session_key: Terminal session key, e.g. ``"main"``.
        :returns: ``True`` when an entry was moved, ``False`` when the
            source entry did not exist.
        :raises RuntimeError: If the target conversation already has an
            entry with the same terminal name and session key.
        """
        key = (terminal_name, session_key)
        source_lock_key = (source_conversation_id, terminal_name, session_key)
        target_lock_key = (target_conversation_id, terminal_name, session_key)
        with self._lock:
            source_slot = self._by_conversation.get(source_conversation_id)
            if source_slot is None:
                return False
            instance = source_slot.get(key)
            if instance is None:
                return False
            target_slot = self._by_conversation.setdefault(target_conversation_id, {})
            if key in target_slot:
                raise RuntimeError(
                    f"Terminal {terminal_name!r}:{session_key!r} already exists for "
                    f"conversation {target_conversation_id!r}"
                )

            source_slot.pop(key)
            if not source_slot:
                self._by_conversation.pop(source_conversation_id, None)
            target_slot[key] = instance
            instance.lifecycle_trace.transfer_session(target_conversation_id)

            lock = self._instance_locks.pop(source_lock_key, None)
            self._instance_locks[target_lock_key] = lock or threading.Lock()
        forwarder = self.notification_forwarder
        if forwarder is not None and instance.notification_spool is not None:
            forwarder.unwatch(
                NotificationSource(source_conversation_id, terminal_name, session_key)
            )
            forwarder.watch(
                NotificationSource(target_conversation_id, terminal_name, session_key),
                instance.notification_spool,
            )
        return True

    async def close(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        *,
        expected: TerminalInstance | None = None,
    ) -> bool:
        """Close one terminal and remove it from the registry.

        Idempotent: closing a non-existent or already-closed terminal
        returns ``False`` without raising. This matches the
        ``sys_terminal_close`` tool's contract — the LLM may close
        the same terminal twice without seeing an error.

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key.
        :param expected: When given, close only if this exact instance
            still occupies the key. A caller that wants to retract the
            instance IT published must pass it: the key can have been
            reassigned to a successor in the meantime, and closing by key
            alone would terminate that successor instead. Compared under
            the registry lock, so no other writer can swap the instance
            between the check and the removal.
        :returns: ``True`` if a live instance was closed, ``False``
            if no live instance was found (already-closed or
            never-launched), or if *expected* no longer occupies the key.
        """
        key = (terminal_name, session_key)
        with self._lock:
            slot = self._by_conversation.get(conversation_id)
            if slot is None:
                return False
            if expected is not None and slot.get(key) is not expected:
                return False
            instance = slot.pop(key, None)
            if not slot:
                # Drop the empty per-conversation dict so memory
                # doesn't grow with stale conversation ids.
                self._by_conversation.pop(conversation_id, None)
            # Drop the per-instance lock too so subsequent
            # ``get_instance_lock`` calls return ``None`` for this
            # closed instance (callers surface a "not running"
            # error to the LLM).
            self._instance_locks.pop((conversation_id, terminal_name, session_key), None)
        if instance is None:
            return False
        if self.notification_forwarder is not None:
            self.notification_forwarder.unwatch(
                NotificationSource(conversation_id, terminal_name, session_key)
            )
        try:
            await asyncio.wait_for(instance.close(), timeout=_CLOSE_TIMEOUT_S)
        except TimeoutError:
            logger.warning(
                "Terminal close timed out for %s:%s in conv %s",
                terminal_name,
                session_key,
                conversation_id,
            )
        return True

    async def cleanup_conversation(self, conversation_id: str) -> None:
        """Close every terminal owned by *conversation_id*.

        Called from the workflow's ``finally:`` block at workflow
        exit (any of completed / failed / cancelled). Idempotent:
        no-op when the conversation has no terminals.

        Per ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §4.4, this is **not**
        checkpointed: tmux kills are idempotent external side
        effects, the workflow doesn't read from terminals after
        exit, and step wrappers exist to checkpoint results the
        workflow consumes — not for fire-and-forget cleanup.

        Each ``instance.close()`` is bounded by ``_CLOSE_TIMEOUT_S``
        via ``asyncio.wait_for`` so a wedged tmux session can't stall
        cleanup. Timeouts and exceptions are logged and swallowed; the
        rest of the cleanup proceeds.

        :param conversation_id: The conversation being torn down.
        """
        with self._lock:
            slot = self._by_conversation.pop(conversation_id, None)
            # Drop every per-instance lock owned by this conversation.
            # Iterate over `slot` (the just-popped per-conv map) for the
            # canonical (name, key) pairs.
            if slot:
                for name, sess in slot:
                    self._instance_locks.pop((conversation_id, name, sess), None)
        if not slot:
            return
        if self.notification_forwarder is not None:
            self.notification_forwarder.unwatch_conversation(conversation_id)
        for (name, key), instance in slot.items():
            try:
                await asyncio.wait_for(instance.close(), timeout=_CLOSE_TIMEOUT_S)
            except TimeoutError:
                logger.warning(
                    "cleanup_conversation: close timed out for %s:%s in conv %s",
                    name,
                    key,
                    conversation_id,
                )
            except Exception:
                # We're in a workflow finally block; raising here would
                # mask the original workflow result. Log and move on.
                logger.exception(
                    "cleanup_conversation: close failed for %s:%s in conv %s",
                    name,
                    key,
                    conversation_id,
                )

    async def shutdown(self) -> None:
        """Tear down every registered terminal across all conversations.

        Called from the FastAPI server's lifespan shutdown handler.
        Iterates every conversation slot and closes each instance,
        bounded by ``_CLOSE_TIMEOUT_S`` per instance. Best-effort —
        a stuck instance shouldn't block the rest of Omnigent shutdown.
        """
        with self._lock:
            slots = list(self._by_conversation.items())
            self._by_conversation.clear()
            # AP-shutdown clears all instance locks too — every
            # conversation's terminals are being torn down.
            self._instance_locks.clear()
        if self.notification_forwarder is not None:
            self.notification_forwarder.stop()
        for conversation_id, slot in slots:
            for (name, key), instance in slot.items():
                try:
                    await asyncio.wait_for(instance.close(), timeout=_CLOSE_TIMEOUT_S)
                except TimeoutError:
                    logger.warning(
                        "shutdown: close timed out for %s:%s in conv %s",
                        name,
                        key,
                        conversation_id,
                    )
                except Exception:
                    logger.exception(
                        "shutdown: close failed for %s:%s in conv %s",
                        name,
                        key,
                        conversation_id,
                    )

    def active_conversation_ids(self) -> list[str]:
        """Return ids of conversations with at least one registered terminal.

        Used by tests. Snapshot semantics — the list reflects state
        at call time.

        :returns: List of conversation ids currently in the registry.
        """
        with self._lock:
            return list(self._by_conversation.keys())
