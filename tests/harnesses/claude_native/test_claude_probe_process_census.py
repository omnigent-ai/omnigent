"""Keep native model discovery responsive without moving signal ownership."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import threading
import time
import unittest
from typing import cast
from unittest.mock import Mock, patch

from omnigent.harnesses.claude_native import main as claude_native
from omnigent.inner import _proc, _subprocess_lifecycle


class ClaudeProbeProcessCensusTest(unittest.IsolatedAsyncioTestCase):
    async def _exercise_admission(self, *, alias: bool, cancel: bool) -> None:
        release = asyncio.Event()
        four_started = asyncio.Event()
        children: list[Child] = []

        class Transport:
            closed = 0

            def is_closing(self) -> bool:
                return self.closed != 0

            def close(self) -> None:
                self.closed += 1

        class Child:
            pid = None
            returncode: int | None = None

            def __init__(self) -> None:
                self._transport = Transport()
                self.exited = asyncio.Event()

            async def communicate(self, _input: bytes | None = None) -> tuple[bytes, bytes]:
                if len(children) == 4:
                    four_started.set()
                await release.wait()
                self.returncode = 0
                self.exited.set()
                return b'{"type":"system","subtype":"init","model":"fixture-model"}\n', b""

            async def wait(self) -> int:
                await self.exited.wait()
                return self.returncode or 0

            def kill(self) -> None:
                self.returncode = -9
                self.exited.set()

            def terminate(self) -> None:
                self.returncode = -15
                self.exited.set()

        async def spawn(*_args: object, **_kwargs: object) -> Child:
            child = Child()
            children.append(child)
            return child

        async def call_probe() -> object:
            if alias:
                return await claude_native._resolve_claude_model_alias(None, "fixture")
            return await claude_native._run_claude_model_probe(None, stream_input=False)

        # Controlled child handles keep four probes admitted; no OS process exists.
        with (
            patch.object(
                claude_native,
                "_claude_model_probe_invocation",
                return_value=("fixture-probe", [], {}),
            ),
            patch.object(asyncio, "create_subprocess_exec", side_effect=spawn),
        ):
            active = [asyncio.create_task(call_probe()) for _ in range(4)]
            try:
                await asyncio.wait_for(four_started.wait(), timeout=2)
                if cancel:
                    queued = asyncio.create_task(call_probe())
                    await asyncio.sleep(0)
                    queued.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await queued
                else:
                    with patch.object(claude_native, "_CLAUDE_MODEL_PROBE_TIMEOUT_S", 0.01):
                        self.assertEqual(await call_probe(), {} if alias else None)
                self.assertEqual(
                    len(children), 4, "a cancelled or expired queued probe spawned another child"
                )
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*active), timeout=2)
            self.assertTrue(all(child._transport.closed == 1 for child in children))

    async def _exercise_expired_preparation(self, *, alias: bool) -> None:
        spawns: list[object] = []

        def prepare(*_args: object, **_kwargs: object) -> tuple[str, list[str], dict[str, str]]:
            time.sleep(0.02)
            return "fixture-probe", [], {}

        async def spawn(*args: object, **_kwargs: object) -> None:
            spawns.append(args)
            raise AssertionError("expired model-probe preparation spawned a child")

        # Preparation models a slow external configuration/launcher lookup.
        with (
            patch.object(claude_native, "_claude_model_probe_invocation", side_effect=prepare),
            patch.object(claude_native, "_CLAUDE_MODEL_PROBE_TIMEOUT_S", 0.005),
            patch.object(asyncio, "create_subprocess_exec", side_effect=spawn),
        ):
            result = (
                await claude_native._resolve_claude_model_alias(None, "fixture")
                if alias
                else await claude_native._run_claude_model_probe(None, stream_input=False)
            )
        self.assertEqual(result, {} if alias else None)
        self.assertEqual(spawns, [])

    async def _exercise_probe(
        self,
        *,
        alias: bool,
        census_phase: str,
        gate_census: bool = False,
        cancel_during_census: bool = False,
        fail_birth_once: bool = False,
        deny_birth: bool = False,
        communicate_error: bool = False,
        cleanup_identity_error: bool = False,
        reuse_root_after_registration: bool = False,
    ) -> None:
        loop_thread = threading.get_ident()
        loop = asyncio.get_running_loop()
        phase = "registration"
        census_threads: list[int] = []
        signal_threads: list[int] = []
        group_signals: list[int] = []
        close_threads: list[int] = []
        wait_threads: list[int] = []
        child_exited = asyncio.Event()
        birth_failed = False
        observed_birth = 1.0
        scan_started, release_scan, pulse_seen = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        cancellation_seen = threading.Event()
        progress_before_release: list[bool] = []
        ownership_held_on_cancel: list[bool] = []
        controller: threading.Thread | None = None
        output = (
            b'{"type":"system","subtype":"init","model":"fixture-model"}\n'
            b'{"type":"result","result":"Current model: Fixture Model"}\n'
        )

        class Transport:
            def is_closing(self) -> bool:
                return bool(close_threads)

            def close(self) -> None:
                close_threads.append(threading.get_ident())

        class Child:
            pid = os.getpid() + 1_000_000
            returncode: int | None = None
            _transport = Transport()

            async def communicate(self, _input: bytes | None = None) -> tuple[bytes, bytes]:
                nonlocal phase, observed_birth
                if reuse_root_after_registration:
                    # The original child's exit notification has not reached this handle.
                    phase = "cleanup"
                    observed_birth = 2.0
                    raise TimeoutError("controlled timeout after root PID reuse")
                if communicate_error:
                    phase = "cleanup"
                    raise OSError("controlled probe pipe failure")
                if census_phase == "cleanup":
                    phase = "cleanup"
                    raise TimeoutError("controlled native probe timeout")
                self.returncode = 0
                child_exited.set()
                return output, b""

            async def wait(self) -> int:
                wait_threads.append(threading.get_ident())
                if self.returncode is None:
                    await child_exited.wait()
                return self.returncode or 0

            def kill(self) -> None:
                signal_threads.append(threading.get_ident())
                self.returncode = -9
                child_exited.set()

            def terminate(self) -> None:
                signal_threads.append(threading.get_ident())
                self.returncode = -15
                child_exited.set()

        child = Child()

        class ObservedProcess:
            def __init__(self, pid: int) -> None:
                self.pid = pid

            def create_time(self) -> float:
                nonlocal birth_failed
                if fail_birth_once and not birth_failed:
                    birth_failed = True
                    raise RuntimeError("controlled process metadata failure")
                if deny_birth:
                    raise _proc.psutil.AccessDenied(self.pid)
                if (
                    cleanup_identity_error
                    and phase == "cleanup"
                    and threading.get_ident() == loop_thread
                ):
                    raise OSError(errno.EIO, "controlled cleanup metadata read failure")
                return observed_birth

            def children(self, recursive: bool = False) -> list[ObservedProcess]:
                if phase == census_phase:
                    census_threads.append(threading.get_ident())
                    if gate_census:
                        scan_started.set()
                        assert release_scan.wait(5), "controlled OS census was not released"
                    else:
                        assert threading.get_ident() != loop_thread, (
                            "recursive process census blocked the event loop"
                        )
                return []

            def kill(self) -> None:
                child.kill()

            def terminate(self) -> None:
                child.terminate()

        async def spawn(*_args: object, **_kwargs: object) -> Child:
            return child

        def signal_group(_pid: int, _signal: int) -> None:
            group_signals.append(_pid)
            child.kill()

        async def call_probe() -> object:
            if alias:
                return await claude_native._resolve_claude_model_alias(None, "fixture")
            return await claude_native._run_claude_model_probe(None, stream_input=False)

        # Only the external CLI and OS process table/signals are controlled.
        # The probe, registration, census and ownership policy remain real.
        with (
            patch.object(
                claude_native,
                "_claude_model_probe_invocation",
                return_value=("fixture-probe", [], {}),
            ),
            patch.object(asyncio, "create_subprocess_exec", side_effect=spawn),
            patch.object(_proc.psutil, "Process", ObservedProcess),
            patch.object(_proc, "_getpgid_fn", side_effect=lambda pid: 999 if pid == 0 else pid),
            patch.object(_proc, "_killpg_fn", side_effect=signal_group),
        ):
            probe_task = asyncio.create_task(call_probe())

            def check_second_cancel() -> None:
                ownership_held_on_cancel.append(not probe_task.done() and not close_threads)
                cancellation_seen.set()

            def check_first_cancel() -> None:
                ownership_held_on_cancel.append(not probe_task.done() and not close_threads)
                probe_task.cancel()
                loop.call_soon(check_second_cancel)

            def cancel_probe() -> None:
                probe_task.cancel()
                loop.call_soon(check_first_cancel)

            def release_after_progress() -> None:
                if scan_started.wait(5):
                    loop.call_soon_threadsafe(pulse_seen.set)
                    progress_before_release.append(pulse_seen.wait(1))
                    if cancel_during_census:
                        loop.call_soon_threadsafe(cancel_probe)
                        cancellation_seen.wait(1)
                release_scan.set()

            if gate_census:
                controller = threading.Thread(target=release_after_progress)
                controller.start()
            try:
                if fail_birth_once or communicate_error or cleanup_identity_error:
                    error_type = RuntimeError if fail_birth_once else OSError
                    diagnostic = (
                        "controlled process metadata failure"
                        if fail_birth_once
                        else "controlled cleanup metadata read failure"
                        if cleanup_identity_error
                        else "controlled probe pipe failure"
                    )
                    with self.assertRaisesRegex(error_type, diagnostic):
                        await probe_task
                elif reuse_root_after_registration:
                    started = loop.time()
                    with (
                        self.assertLogs(
                            _subprocess_lifecycle.logger, level="ERROR"
                        ) as cleanup_logs,
                        self.assertLogs(claude_native._logger, level="DEBUG") as probe_logs,
                    ):
                        result = await asyncio.wait_for(probe_task, timeout=4)
                    self.assertLess(loop.time() - started, 4)
                    self.assertEqual(result, {} if alias else None)
                    diagnostic = (
                        "Claude alias resolution timed out"
                        if alias
                        else "Claude model probe timed out"
                    )
                    self.assertTrue(any(diagnostic in message for message in probe_logs.output))
                    self.assertTrue(
                        any(
                            "Owned subprocess handle changed before transport cleanup" in message
                            for message in cleanup_logs.output
                        )
                    )
                    self.assertEqual(observed_birth, 2.0)
                    self.assertEqual(
                        signal_threads, [], "replacement PID received a direct or per-PID signal"
                    )
                    self.assertEqual(
                        group_signals, [], "replacement PID authorized a group signal"
                    )
                    self.assertIsNone(child.returncode)
                    self.assertGreaterEqual(
                        len(wait_threads),
                        3,
                        "bounded tree and direct-handle reap paths were not reached",
                    )
                    self.assertNotIn(child, _proc._process_tree_owners)
                elif cancel_during_census:
                    with self.assertRaises(asyncio.CancelledError):
                        await probe_task
                    self.assertEqual(ownership_held_on_cancel, [True, True])
                else:
                    if census_phase == "cleanup":
                        with self.assertLogs(
                            claude_native._logger, level="DEBUG"
                        ) as observed_logs:
                            result = await probe_task
                        diagnostic = (
                            "Claude alias resolution timed out"
                            if alias
                            else "Claude model probe timed out"
                        )
                        self.assertTrue(
                            any(diagnostic in message for message in observed_logs.output)
                        )
                        expected = {} if alias else None
                    else:
                        result = await probe_task
                        expected = (
                            {"model": "fixture-model", "label": "Fixture Model"}
                            if alias
                            else output.decode()
                        )
                    self.assertEqual(result, expected)
                if not (fail_birth_once or deny_birth):
                    self.assertTrue(
                        census_threads, "the test never reached the selected recursive census"
                    )
                if gate_census:
                    self.assertEqual(
                        progress_before_release, [True], "loop progress waited for the OS census"
                    )
                self.assertEqual(
                    close_threads, [] if reuse_root_after_registration else [loop_thread]
                )
                self.assertTrue(all(thread == loop_thread for thread in signal_threads))
                if census_phase == "cleanup" or cancel_during_census or fail_birth_once:
                    self.assertTrue(signal_threads)
                    self.assertIn(child.returncode, (-9, -15))
                    self.assertTrue(wait_threads, "interrupted child was not joined/reaped")
            finally:
                release_scan.set()
                if controller is not None:
                    await asyncio.to_thread(controller.join, 5)
                    self.assertFalse(controller.is_alive(), "OS census controller did not stop")
                _proc._owned_process_groups.pop(child, None)
                _proc._owned_process_identities.pop(child, None)

    async def test_alias_registration_does_not_scan_on_the_loop(self) -> None:
        await self._exercise_probe(alias=True, census_phase="registration")

    async def test_catalog_registration_does_not_scan_on_the_loop(self) -> None:
        await self._exercise_probe(alias=False, census_phase="registration")

    async def test_alias_cleanup_does_not_scan_on_the_loop(self) -> None:
        await self._exercise_probe(alias=True, census_phase="cleanup")

    async def test_catalog_cleanup_does_not_scan_on_the_loop(self) -> None:
        await self._exercise_probe(alias=False, census_phase="cleanup")

    async def test_alias_keeps_loop_responsive_during_registration(self) -> None:
        await self._exercise_probe(alias=True, census_phase="registration", gate_census=True)

    async def test_catalog_keeps_loop_responsive_during_registration(self) -> None:
        await self._exercise_probe(alias=False, census_phase="registration", gate_census=True)

    async def test_alias_cancellation_joins_registration_before_cleanup(self) -> None:
        await self._exercise_probe(
            alias=True, census_phase="registration", gate_census=True, cancel_during_census=True
        )

    async def test_catalog_cancellation_joins_registration_before_cleanup(self) -> None:
        await self._exercise_probe(
            alias=False, census_phase="registration", gate_census=True, cancel_during_census=True
        )

    async def test_alias_repeated_cancellation_joins_cleanup(self) -> None:
        await self._exercise_probe(
            alias=True, census_phase="cleanup", gate_census=True, cancel_during_census=True
        )

    async def test_catalog_repeated_cancellation_joins_cleanup(self) -> None:
        await self._exercise_probe(
            alias=False, census_phase="cleanup", gate_census=True, cancel_during_census=True
        )

    async def test_alias_registration_error_reaps_the_spawned_child(self) -> None:
        await self._exercise_probe(alias=True, census_phase="registration", fail_birth_once=True)

    async def test_catalog_registration_error_reaps_the_spawned_child(self) -> None:
        await self._exercise_probe(alias=False, census_phase="registration", fail_birth_once=True)

    async def test_alias_unreadable_birth_retains_bounded_handle_cleanup(self) -> None:
        await self._exercise_probe(alias=True, census_phase="cleanup", deny_birth=True)

    async def test_catalog_unreadable_birth_retains_bounded_handle_cleanup(self) -> None:
        await self._exercise_probe(alias=False, census_phase="cleanup", deny_birth=True)

    async def test_alias_pipe_failure_reaps_child_and_preserves_error(self) -> None:
        await self._exercise_probe(alias=True, census_phase="cleanup", communicate_error=True)

    async def test_catalog_pipe_failure_reaps_child_and_preserves_error(self) -> None:
        await self._exercise_probe(alias=False, census_phase="cleanup", communicate_error=True)

    async def test_alias_cleanup_metadata_failure_still_joins_and_closes_child(self) -> None:
        await self._exercise_probe(alias=True, census_phase="cleanup", cleanup_identity_error=True)

    async def test_catalog_cleanup_metadata_failure_still_joins_and_closes_child(self) -> None:
        await self._exercise_probe(
            alias=False, census_phase="cleanup", cleanup_identity_error=True
        )

    async def test_alias_direct_cleanup_refuses_a_replacement_root_and_transport(self) -> None:
        await self._exercise_probe(
            alias=True, census_phase="registration", reuse_root_after_registration=True
        )

    async def test_catalog_direct_cleanup_refuses_a_replacement_root_and_transport(self) -> None:
        await self._exercise_probe(
            alias=False, census_phase="registration", reuse_root_after_registration=True
        )

    async def test_alias_expired_queued_probe_does_not_spawn(self) -> None:
        await self._exercise_admission(alias=True, cancel=False)

    async def test_catalog_expired_queued_probe_does_not_spawn(self) -> None:
        await self._exercise_admission(alias=False, cancel=False)

    async def test_alias_cancelled_queued_probe_does_not_spawn(self) -> None:
        await self._exercise_admission(alias=True, cancel=True)

    async def test_catalog_cancelled_queued_probe_does_not_spawn(self) -> None:
        await self._exercise_admission(alias=False, cancel=True)

    async def test_alias_preparation_consumes_the_active_budget(self) -> None:
        await self._exercise_expired_preparation(alias=True)

    async def test_catalog_preparation_consumes_the_active_budget(self) -> None:
        await self._exercise_expired_preparation(alias=False)

    async def _exercise_census_diagnostic(self, *, alias: bool) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        observer = logging.getLogger("controlled-census-observer")
        self.addCleanup(observer.setLevel, observer.level)
        observer.setLevel(logging.INFO)
        handler = Capture()
        observer.addHandler(handler)
        self.addCleanup(observer.removeHandler, handler)
        # Capture the existing diagnostic sink; never attach a real uploader.
        with (
            patch("omnigent.debug_logging.debug_sink_enabled", return_value=True),
            patch("omnigent.debug_logging.audit_event_logger", return_value=observer),
        ):
            await self._exercise_probe(alias=alias, census_phase="registration")

        census = [
            record
            for record in records
            if getattr(record, "event_name", None) == "native_probe_process_census"
        ]
        self.assertEqual(len(census), 1)
        attributes = census[0].__dict__["attributes"]
        self.assertEqual(
            set(attributes),
            {"phase", "elapsed_ms", "applied", "complete", "closing", "process_count"},
        )
        self.assertEqual(attributes["phase"], "registration")
        self.assertIs(attributes["applied"], True)
        self.assertIs(attributes["complete"], True)
        self.assertIs(attributes["closing"], False)
        self.assertEqual(attributes["process_count"], 1)
        self.assertGreaterEqual(attributes["elapsed_ms"], 0)

    async def test_alias_census_diagnostic_has_exposure_and_no_process_identity(self) -> None:
        await self._exercise_census_diagnostic(alias=True)

    async def test_catalog_census_diagnostic_has_exposure_and_no_process_identity(self) -> None:
        await self._exercise_census_diagnostic(alias=False)

    async def _exercise_reused_root(self, *, after_capture: bool) -> None:
        await self._exercise_probe(alias=True, census_phase="registration")
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        root_pid = os.getpid() + 1_000_000
        descendant_pid = root_pid + 1
        root_birth = 1.0
        worker_root_reads = 0
        census_threads: list[int] = []
        signals: list[int] = []
        groups: list[int] = []
        waits: list[int] = []
        replaced = False

        class Child:
            pid = root_pid
            returncode: int | None = None

            async def wait(self) -> int:
                waits.append(threading.get_ident())
                return 0

            def kill(self) -> None:
                signals.append(self.pid)

            def terminate(self) -> None:
                signals.append(self.pid)

        child = Child()

        def replace_root() -> None:
            nonlocal root_birth, replaced
            root_birth = 2.0
            replaced = True
            child.returncode = 0

        class ObservedProcess:
            def __init__(self, pid: int) -> None:
                self.pid = pid

            def create_time(self) -> float:
                nonlocal worker_root_reads
                stamp = root_birth if self.pid == root_pid else 1.0
                if self.pid == root_pid and threading.get_ident() != loop_thread:
                    worker_root_reads += 1
                    if after_capture and worker_root_reads == 3:
                        loop.call_soon_threadsafe(replace_root)
                return stamp

            def children(self, recursive: bool = False) -> list[ObservedProcess]:
                assert recursive
                census_threads.append(threading.get_ident())
                return [ObservedProcess(descendant_pid)]

            def kill(self) -> None:
                signals.append(self.pid)

            def terminate(self) -> None:
                signals.append(self.pid)

        with (
            patch.object(_proc, "IS_POSIX", True),
            patch.object(_proc.psutil, "Process", ObservedProcess),
            patch.object(
                _proc, "_getpgid_fn", side_effect=lambda pid: 999 if pid == 0 else root_pid
            ),
            patch.object(
                _proc, "_killpg_fn", side_effect=lambda pgid, _signal: groups.append(pgid)
            ),
        ):
            owner = _proc.claim_process_tree(child, lifecycle=True)
            try:
                _proc.seed_process_tree(child, owner)
                if not after_capture:
                    replace_root()
                await _subprocess_lifecycle._capture_and_stage_process_tree(
                    cast(asyncio.subprocess.Process, child), owner, phase="registration"
                )
                self.assertTrue(replaced)
                self.assertEqual(owner.identities, {root_pid: 1.0})
                self.assertFalse(owner.census_complete)
                self.assertFalse(_proc.process_handle_identity_current(child, owner))
                self.assertEqual(
                    census_threads, [thread for thread in census_threads if thread != loop_thread]
                )
                self.assertEqual(len(census_threads), 1 if after_capture else 0)
                await _subprocess_lifecycle._kill_owned_process_tree(
                    cast(asyncio.subprocess.Process, child), owner
                )
                self.assertEqual(signals, [], "a replacement PID received a tree or direct signal")
                self.assertEqual(groups, [], "a replacement root authorized a group signal")
                self.assertEqual(waits, [loop_thread])
                self.assertTrue(_proc.process_tree_owner_current(child, owner))
            finally:
                _proc.finish_process_tree(child, owner, release_lifecycle=True)

    async def test_root_reused_before_census_cannot_authorize_signals(self) -> None:
        await self._exercise_reused_root(after_capture=False)

    async def test_root_reused_after_census_await_cannot_authorize_signals(self) -> None:
        await self._exercise_reused_root(after_capture=True)

    async def test_cleanup_yields_before_finding_a_late_live_group_anchor(self) -> None:
        await self._exercise_probe(alias=False, census_phase="registration")
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        root_pid = os.getpid() + 1_000_000
        late_pid = root_pid + 130
        pulse_seen = asyncio.Event()
        priming = True
        group_lookups: list[int] = []
        groups: list[tuple[int, bool, int]] = []
        signals: list[int] = []
        waits: list[int] = []

        class Child:
            pid = root_pid
            returncode: int | None = None

            async def wait(self) -> int:
                waits.append(threading.get_ident())
                return 0

            def kill(self) -> None:
                signals.append(self.pid)

            def terminate(self) -> None:
                signals.append(self.pid)

        child = Child()

        class ObservedProcess:
            def __init__(self, pid: int) -> None:
                self.pid = pid
                if not priming:
                    group_lookups.append(pid)
                    if len(group_lookups) == 64:
                        loop.call_soon(pulse_seen.set)
                    if pid != late_pid:
                        raise _proc.psutil.NoSuchProcess(pid)

            def create_time(self) -> float:
                return 1.0

            def children(self, recursive: bool = False) -> list[ObservedProcess]:
                assert recursive
                return [ObservedProcess(pid) for pid in range(root_pid + 1, late_pid + 1)]

            def kill(self) -> None:
                signals.append(self.pid)

            def terminate(self) -> None:
                signals.append(self.pid)

        def signal_group(pgid: int, _signal: int) -> None:
            groups.append((pgid, pulse_seen.is_set(), threading.get_ident()))

        with (
            patch.object(_proc, "IS_POSIX", True),
            patch.object(_proc.psutil, "Process", ObservedProcess),
            patch.object(
                _proc, "_getpgid_fn", side_effect=lambda pid: 999 if pid == 0 else root_pid
            ),
            patch.object(_proc, "_killpg_fn", side_effect=signal_group),
        ):
            _proc.remember_process_group(child)
            owner = _proc.claim_process_tree(child, lifecycle=True)
            try:
                self.assertEqual(len(owner.identities), 131)
                priming = False
                child.returncode = 0
                await _subprocess_lifecycle._kill_owned_process_tree(
                    cast(asyncio.subprocess.Process, child), owner
                )
                self.assertEqual(groups, [(root_pid, True, loop_thread)])
                self.assertEqual(signals, [late_pid])
                self.assertEqual(waits, [loop_thread])
                self.assertTrue(
                    pulse_seen.is_set(), "group-anchor search starved unrelated loop work"
                )
            finally:
                _proc.finish_process_tree(child, owner, release_lifecycle=True)

    async def test_metadata_registration_cannot_release_an_owned_lifecycle(self) -> None:
        await self._exercise_probe(alias=True, census_phase="registration")
        root_pid = os.getpid() + 1_000_000
        child = Mock(pid=root_pid, returncode=None)
        observed = Mock(pid=root_pid)
        observed.create_time.return_value = 1.0
        observed.children.return_value = []
        with (
            patch.object(_proc, "IS_POSIX", True),
            patch.object(_proc.psutil, "Process", return_value=observed),
            patch.object(
                _proc, "_getpgid_fn", side_effect=lambda pid: 999 if pid == 0 else root_pid
            ),
            patch.object(_proc, "_killpg_fn") as signal_group,
        ):
            owner = _proc.claim_process_tree(child, lifecycle=True)
            replacement = None
            try:
                _proc.seed_process_tree(child, owner)
                snapshot = _proc.capture_process_tree(root_pid, owner.root_birth)
                _proc.remember_process_group(child)
                _proc.finish_process_tree(child, owner)
                self.assertTrue(_proc.process_tree_owner_current(child, owner))
                self.assertTrue(owner.lifecycle_owned)
                self.assertEqual(_proc._owned_process_identities[child], {root_pid: 1.0})
                _proc.finish_process_tree(child, owner, release_lifecycle=True)
                self.assertTrue(owner.closed)
                self.assertFalse(owner.lifecycle_owned)
                self.assertNotIn(child, _proc._process_tree_owners)
                self.assertNotIn(child, _proc._owned_process_groups)
                self.assertNotIn(child, _proc._owned_process_identities)
                replacement = _proc.begin_process_tree(child)
                self.assertIsNot(replacement, owner)
                self.assertFalse(_proc.apply_process_tree_snapshot(child, owner, snapshot))
                _proc.finish_process_tree(child, owner, release_lifecycle=True)
                self.assertTrue(_proc.process_tree_owner_current(child, replacement))
                self.assertEqual(replacement.identities, {root_pid: 1.0})
                signal_group.assert_not_called()
                child.kill.assert_not_called()
                child.terminate.assert_not_called()
            finally:
                _proc.finish_process_tree(child, owner, release_lifecycle=True)
                if replacement is not None:
                    _proc.finish_process_tree(child, replacement)

    async def test_probe_offloads_census_and_preserves_windows_registration_noop(self) -> None:
        await self._exercise_probe(alias=False, census_phase="registration")
        child = Mock(pid=os.getpid() + 1_000_000, returncode=None)
        with (
            patch.object(_proc, "IS_POSIX", False),
            patch.object(
                _proc.psutil,
                "Process",
                side_effect=AssertionError("Windows registration read the process table"),
            ) as process_table,
            patch.object(
                _proc,
                "_getpgid_fn",
                side_effect=AssertionError("Windows registration looked up a POSIX group"),
            ),
        ):
            _proc.remember_process_group(child)
            self.assertNotIn(child, _proc._owned_process_groups)
            self.assertNotIn(child, _proc._owned_process_identities)
            self.assertNotIn(child, getattr(_proc, "_process_tree_owners", {}))
            process_table.assert_not_called()
            child.kill.assert_not_called()
            child.terminate.assert_not_called()

    def test_cleanup_does_not_repeat_a_census_that_exceeded_its_budget(self) -> None:
        child = Mock(pid=os.getpid() + 1_000_000, returncode=None)
        observed = Mock(pid=child.pid)
        observed.create_time.return_value = 1.0
        elapsed = 0.0
        census_calls = 0

        def census(*, recursive: bool) -> list[object]:
            nonlocal elapsed, census_calls
            self.assertTrue(recursive)
            census_calls += 1
            elapsed += 1.0
            return []

        observed.children.side_effect = census
        # The external clock and OS table make an over-budget scan deterministic.
        with (
            patch.object(_proc.psutil, "Process", return_value=observed),
            patch.object(_proc, "_getpgid_fn", side_effect=lambda pid: 999 if pid == 0 else pid),
            patch.object(_proc, "_killpg_fn"),
            patch.object(_proc.time, "monotonic", side_effect=lambda: elapsed),
        ):
            try:
                _proc.remember_process_group(child)
                census_calls = 0
                elapsed = 0.0
                _proc.kill_tree(child)
                self.assertEqual(
                    census_calls,
                    1,
                    "cleanup restarted a full scan after its census budget expired",
                )
            finally:
                _proc._owned_process_groups.pop(child, None)
                _proc._owned_process_identities.pop(child, None)
