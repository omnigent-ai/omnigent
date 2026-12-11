"""Tests for the host's single-flight model checks and their failure backoff."""

from __future__ import annotations

import asyncio

import pytest

from omnigent.host.model_checks import (
    PROBE_FAILED,
    PROBE_PENDING,
    PROBE_TIMEOUT,
    ModelCheckAnswer,
    ModelChecks,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class _Check:
    """A model check the test finishes by hand, counting how often it runs."""

    def __init__(self) -> None:
        self.runs = 0
        self._outcomes: list[asyncio.Future[tuple[str | None, str]]] = []

    async def __call__(self) -> tuple[str | None, str]:
        self.runs += 1
        outcome: asyncio.Future[tuple[str | None, str]] = (
            asyncio.get_running_loop().create_future()
        )
        self._outcomes.append(outcome)
        return await outcome

    def finish(self, value: str | None, reason: str = PROBE_FAILED) -> None:
        self._outcomes[-1].set_result((value, reason))


def _checks(clock: _Clock, answer_within_s: float = 0.05) -> ModelChecks[str]:
    return ModelChecks(
        answer_within_s=answer_within_s,
        pending_retry_s=5.0,
        backoff_initial_s=60.0,
        backoff_max_s=600.0,
        clock=clock,
    )


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_requests_during_a_check_share_it_and_hear_pending() -> None:
    clock, check = _Clock(), _Check()
    checks = _checks(clock)

    first, second = await asyncio.gather(
        checks.answer("claude-native", check), checks.answer("claude-native", check)
    )

    assert first == second == ModelCheckAnswer(None, PROBE_PENDING, 5.0)
    assert check.runs == 1


async def test_a_check_that_finishes_in_time_answers_with_its_value() -> None:
    clock, check = _Clock(), _Check()
    checks = _checks(clock, answer_within_s=1.0)

    answer = asyncio.create_task(checks.answer("claude-native", check))
    await _settle()
    check.finish("catalog")

    assert await answer == ModelCheckAnswer("catalog")


async def test_a_failed_check_backs_off_doubling_up_to_the_cap() -> None:
    clock, check = _Clock(), _Check()
    checks = _checks(clock)

    for expected_backoff in (60.0, 120.0, 240.0, 480.0, 600.0, 600.0):
        pending = asyncio.create_task(checks.answer("claude-native", check))
        await _settle()
        check.finish(None, PROBE_TIMEOUT)
        assert await pending == ModelCheckAnswer(None, PROBE_TIMEOUT, expected_backoff)
        runs = check.runs
        clock.now += expected_backoff - 1
        # Inside the backoff the failure is answered at once, without running the check.
        assert await checks.answer("claude-native", check) == ModelCheckAnswer(
            None, PROBE_TIMEOUT, 1.0
        )
        assert check.runs == runs
        clock.now += 1


async def test_refresh_runs_the_check_without_ending_the_backoff_for_other_requests() -> None:
    clock, check = _Clock(), _Check()
    checks = _checks(clock)
    first = asyncio.create_task(checks.answer("codex-native", check))
    await _settle()
    check.finish(None)
    assert (await first).reason == PROBE_FAILED

    forced = await checks.answer("codex-native", check, refresh=True)
    assert forced == ModelCheckAnswer(None, PROBE_PENDING, 5.0)
    assert check.runs == 2
    # Another picker keeps hearing the failure while the forced check runs.
    assert (await checks.answer("codex-native", check)).reason == PROBE_FAILED
    assert check.runs == 2
    # Only a success ends the backoff for everyone.
    check.finish("catalog")
    await _settle()
    clock.now += 1
    assert await checks.answer("codex-native", check) == ModelCheckAnswer(None, PROBE_PENDING, 5.0)
    assert check.runs == 3


async def test_a_check_that_raises_is_a_failed_check() -> None:
    clock = _Clock()
    checks = _checks(clock, answer_within_s=1.0)

    async def _crash() -> tuple[str | None, str]:
        raise RuntimeError("probe exploded")

    assert await checks.answer("codex-native", _crash) == ModelCheckAnswer(
        None, PROBE_FAILED, 60.0
    )


async def test_settle_waits_for_the_check_and_skips_it_during_a_backoff() -> None:
    clock, check = _Clock(), _Check()
    checks = _checks(clock)

    settling = asyncio.create_task(checks.settle("claude-native", check))
    await _settle()
    check.finish(None)
    assert await settling is None
    assert await checks.settle("claude-native", check) is None
    assert check.runs == 1


async def test_shutdown_cancels_a_running_check() -> None:
    clock, check = _Clock(), _Check()
    checks = _checks(clock)
    await checks.answer("claude-native", check)

    await checks.shutdown()

    with pytest.raises(asyncio.InvalidStateError):
        check.finish("too late")
