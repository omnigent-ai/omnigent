"""Lifetime-bound network grants, without proxy or sandbox activation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, dataclass
from threading import Barrier, Event, Lock
from unittest.mock import Mock

import pytest

from omnigent.inner.egress.grants import SandboxNetworkGrants


@dataclass
class FakeClock:
    now: float = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def grants(clock: FakeClock) -> SandboxNetworkGrants:
    return SandboxNetworkGrants(
        {("api.example.test", 443), ("api.example.test", 8443)},
        max_duration=30,
        clock=clock,
    )


@pytest.mark.parametrize("read", ["allows", "allows_without_waiting"])
def test_explicit_grant_and_exact_bound_policy(grants: SandboxNetworkGrants, read: str) -> None:
    allows = getattr(grants, read)
    initial = grants.inspect("api.example.test", 443)
    assert allows.__self__ is grants
    assert initial.version == 0
    assert not initial.allowed_at_inspection
    assert initial.expires_at is None
    assert not allows("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=initial.version,
        expires_at=120,
    )
    current = grants.inspect("api.example.test", 443)
    assert current.allowed_at_inspection
    assert current.version == 1
    assert current.expires_at == 120
    assert allows("API.EXAMPLE.TEST", 443)
    assert not allows("api.example.test", 8443)
    assert not allows("other.example.test", 443)
    assert not allows("sub.api.example.test", 443)
    with pytest.raises(FrozenInstanceError):
        current.version = 10
    assert not initial.allowed_at_inspection


def test_independent_instances_and_constructor_copy(clock: FakeClock) -> None:
    trusted = {("api.example.test", 443)}
    first = SandboxNetworkGrants(trusted, max_duration=30, clock=clock)
    second = SandboxNetworkGrants(trusted, max_duration=30, clock=clock)
    initial = first.inspect("api.example.test", 443)
    assert initial.generation is not second.inspect("api.example.test", 443).generation
    trusted.add(("other.example.test", 443))
    assert first.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=120,
    )
    assert first.allows("api.example.test", 443)
    assert not second.allows("api.example.test", 443)
    assert not second.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=120,
    )
    assert not second.revoke(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
    )
    for instance in (first, second):
        assert not instance.allows("other.example.test", 443)
        with pytest.raises(ValueError, match="trusted"):
            instance.inspect("other.example.test", 443)


@pytest.mark.parametrize("observe_expiry", [False, True])
def test_expiry_invalidates_pending_updates(
    grants: SandboxNetworkGrants,
    clock: FakeClock,
    observe_expiry: bool,
) -> None:
    initial = grants.inspect("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=110,
    )
    clock.now = 109.999
    assert grants.allows("api.example.test", 443)
    clock.now = 110
    if observe_expiry:
        assert not grants.allows("api.example.test", 443)
    assert not grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=1,
        expires_at=130,
    )
    expired = grants.inspect("api.example.test", 443)
    assert expired.version == 2
    assert not expired.allowed_at_inspection
    assert expired.expires_at is None
    assert grants.inspect("api.example.test", 443) == expired
    # A fresh decision can grant again after observing expiry.
    assert grants.grant(
        "api.example.test",
        443,
        generation=expired.generation,
        expected_version=expired.version,
        expires_at=130,
    )
    assert grants.allows("api.example.test", 443)


def test_retries_do_not_extend_or_restore_access(
    grants: SandboxNetworkGrants,
    clock: FakeClock,
) -> None:
    initial = grants.inspect("api.example.test", 443)
    command = {"generation": initial.generation, "expected_version": 0, "expires_at": 110}
    assert grants.grant("api.example.test", 443, **command)
    clock.now = 105
    assert not grants.grant("api.example.test", 443, **command)
    assert not grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=130,
    )
    assert grants.inspect("api.example.test", 443).expires_at == 110
    assert grants.revoke(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=1,
    )
    assert not grants.revoke(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=1,
    )
    assert not grants.grant("api.example.test", 443, **command)
    assert not grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=1,
        expires_at=130,
    )
    assert not grants.allows("api.example.test", 443)
    assert grants.inspect("api.example.test", 443).version == 2


def test_out_of_order_commands_require_current_version(grants: SandboxNetworkGrants) -> None:
    initial = grants.inspect("api.example.test", 443)
    assert not grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=1,
        expires_at=120,
    )
    # Revoking a denied destination invalidates an outstanding initial grant.
    assert grants.revoke(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
    )
    assert not grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=120,
    )
    assert not grants.revoke(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=2,
    )
    assert not grants.allows("api.example.test", 443)


@pytest.mark.parametrize(
    "host,port",
    [
        ("API.EXAMPLE.TEST", 443),
        ("192.0.2.1", 1),
        ("2001:0DB8:0:0:0:0:0:1", 65535),
        ("xn--bcher-kva.example", 443),
        ("a" * 63 + ".example", 443),
        (".".join(["a" * 63] * 3 + ["b" * 61]), 443),
    ],
)
def test_valid_destination_forms(host: str, port: int, clock: FakeClock) -> None:
    instance = SandboxNetworkGrants({(host, port)}, max_duration=30, clock=clock)
    initial = instance.inspect(host, port)
    assert instance.grant(
        host,
        port,
        generation=initial.generation,
        expected_version=0,
        expires_at=120,
    )
    assert instance.allows(host, port)
    if ":" in host:
        assert instance.allows("2001:db8::1", port)


@pytest.mark.parametrize(
    "host",
    [
        "",
        "*",
        "*.example.test",
        "https://api.example.test",
        "api.example.test:443",
        "api.example.test/path",
        "user@api.example.test",
        "api.example.test?query",
        "api.example.test#fragment",
        "api.example.test.",
        ".example.test",
        "api..example.test",
        "-api.example.test",
        "api-.example.test",
        "api_example.test",
        " api.example.test",
        "api.example.test ",
        "api.example.test\n",
        "api\x00.example.test",
        "api%2eexample.test",
        "b\u00fccher.example",
        "localhost",
        "127.1",
        "2130706433",
        "0177.0.0.1",
        "0x7f000001",
        "0x7f.0.0.1",
        "192.0.2.999",
        "192.0.2.1/32",
        "[2001:db8::1]",
        "fe80::1%eth0",
        "a" * 64 + ".example",
        ".".join(["a" * 63] * 4),
        None,
        123,
    ],
)
def test_invalid_hosts_fail_closed(host: str, grants: SandboxNetworkGrants) -> None:
    with pytest.raises(ValueError, match="host"):
        SandboxNetworkGrants({(host, 443)}, max_duration=30)
    assert not grants.allows(host, 443)
    with pytest.raises(ValueError, match="host"):
        grants.inspect(host, 443)


@pytest.mark.parametrize("port", [True, False, 0, -1, 65536, 443.0, "443", None])
def test_invalid_ports_fail_closed(port: int, grants: SandboxNetworkGrants) -> None:
    with pytest.raises(ValueError, match="port"):
        SandboxNetworkGrants({("api.example.test", port)}, max_duration=30)
    assert not grants.allows("api.example.test", port)


@pytest.mark.parametrize("duration", [0, -1, float("nan"), float("inf"), True, "30", 10**400])
def test_invalid_duration(duration: float) -> None:
    with pytest.raises(ValueError, match="duration"):
        SandboxNetworkGrants({("api.example.test", 443)}, max_duration=duration)


@pytest.mark.parametrize("destinations", [[("api.example.test",)], ["api.example.test"], None])
def test_invalid_trusted_collection(destinations: object) -> None:
    with pytest.raises(ValueError, match="destinations"):
        SandboxNetworkGrants(destinations, max_duration=30)


def test_trusted_collection_is_bounded_and_can_be_empty(clock: FakeClock) -> None:
    with pytest.raises(ValueError, match="256"):
        SandboxNetworkGrants(
            {("api.example.test", port) for port in range(1, 258)},
            max_duration=30,
        )
    empty = SandboxNetworkGrants(set(), max_duration=30, clock=clock)
    assert not empty.allows("api.example.test", 443)


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), True, "120", 10**400, 131])
def test_invalid_deadlines_do_not_mutate(grants: SandboxNetworkGrants, deadline: float) -> None:
    initial = grants.inspect("api.example.test", 443)
    with pytest.raises(ValueError, match=r"expir|duration"):
        grants.grant(
            "api.example.test",
            443,
            generation=initial.generation,
            expected_version=0,
            expires_at=deadline,
        )
    assert grants.inspect("api.example.test", 443) == initial


@pytest.mark.parametrize("deadline", [99, 100])
def test_delayed_expired_command_is_denied(grants: SandboxNetworkGrants, deadline: float) -> None:
    initial = grants.inspect("api.example.test", 443)
    assert not grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=deadline,
    )
    assert grants.inspect("api.example.test", 443) == initial


@pytest.mark.parametrize("version", [-1, True, 0.0, "0", None])
def test_invalid_versions_do_not_mutate(grants: SandboxNetworkGrants, version: int) -> None:
    initial = grants.inspect("api.example.test", 443)
    for update in (grants.grant, grants.revoke):
        kwargs = {"expires_at": 120} if update == grants.grant else {}
        with pytest.raises(ValueError, match="version"):
            update(
                "api.example.test",
                443,
                generation=initial.generation,
                expected_version=version,
                **kwargs,
            )
    assert grants.inspect("api.example.test", 443) == initial


def test_updates_cannot_add_untrusted_destinations(grants: SandboxNetworkGrants) -> None:
    initial = grants.inspect("api.example.test", 443)
    with pytest.raises(ValueError, match="trusted"):
        grants.grant(
            "other.example.test",
            443,
            generation=initial.generation,
            expected_version=0,
            expires_at=120,
        )
    with pytest.raises(ValueError, match="trusted"):
        grants.revoke(
            "api.example.test",
            444,
            generation=initial.generation,
            expected_version=0,
        )


def test_close_is_terminal_and_idempotent(grants: SandboxNetworkGrants) -> None:
    initial = grants.inspect("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=120,
    )
    grants.close()
    grants.close()
    assert not grants.allows("api.example.test", 443)
    closed = grants.inspect("api.example.test", 443)
    assert closed.closed
    assert not closed.allowed_at_inspection
    assert closed.expires_at is None
    assert not grants.grant(
        "api.example.test",
        443,
        generation=closed.generation,
        expected_version=closed.version,
        expires_at=120,
    )
    assert not grants.revoke(
        "api.example.test",
        443,
        generation=closed.generation,
        expected_version=closed.version,
    )


@pytest.mark.parametrize("failure", ["exception", 99, float("nan"), float("inf"), True, "101"])
@pytest.mark.parametrize("read", ["allows", "allows_without_waiting"])
def test_clock_failure_permanently_closes(failure: object, read: str) -> None:
    reading = [100]

    def clock() -> float:
        if reading[0] == "exception":
            raise RuntimeError("clock unavailable")
        return reading[0]

    instance = SandboxNetworkGrants({("api.example.test", 443)}, max_duration=30, clock=clock)
    initial = instance.inspect("api.example.test", 443)
    assert instance.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=120,
    )
    reading[0] = failure
    assert not getattr(instance, read)("api.example.test", 443)
    reading[0] = 105
    assert instance.inspect("api.example.test", 443).closed
    assert not getattr(instance, read)("api.example.test", 443)


def test_concurrent_grants_accept_only_one_command(grants: SandboxNetworkGrants) -> None:
    initial = grants.inspect("api.example.test", 443)
    ready = Barrier(8)

    def grant(deadline: int) -> bool:
        ready.wait(timeout=5)
        return grants.grant(
            "api.example.test",
            443,
            generation=initial.generation,
            expected_version=0,
            expires_at=deadline,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(grant, range(110, 118)))
    assert sum(results) == 1
    current = grants.inspect("api.example.test", 443)
    assert current.version == 1
    assert current.expires_at == 110 + results.index(True)


@pytest.mark.parametrize("revoke_first", [True, False])
def test_concurrent_grant_and_revoke_use_observed_versions(
    grants: SandboxNetworkGrants,
    revoke_first: bool,
) -> None:
    initial = grants.inspect("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=110,
    )
    grant_decided = Event()
    revoke_decided = Event()
    first_update_done = Event()

    def grant() -> bool:
        observed = grants.inspect("api.example.test", 443)
        grant_decided.set()
        assert revoke_decided.wait(timeout=5)
        if revoke_first:
            assert first_update_done.wait(timeout=5)
        applied = grants.grant(
            "api.example.test",
            443,
            generation=observed.generation,
            expected_version=observed.version,
            expires_at=130,
        )
        if not revoke_first:
            first_update_done.set()
        return applied

    def revoke() -> bool:
        observed = grants.inspect("api.example.test", 443)
        revoke_decided.set()
        assert grant_decided.wait(timeout=5)
        if not revoke_first:
            assert first_update_done.wait(timeout=5)
        applied = grants.revoke(
            "api.example.test",
            443,
            generation=observed.generation,
            expected_version=observed.version,
        )
        if revoke_first:
            first_update_done.set()
        if not applied:
            fresh = grants.inspect("api.example.test", 443)
            assert grants.revoke(
                "api.example.test",
                443,
                generation=fresh.generation,
                expected_version=fresh.version,
            )
        return applied

    # Both decisions precede either update; every wait is outside the grant lock.
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending_grant = executor.submit(grant)
        pending_revoke = executor.submit(revoke)
        assert pending_grant.result(timeout=10) is (not revoke_first)
        assert pending_revoke.result(timeout=10) is revoke_first
    assert not grants.allows("api.example.test", 443)
    assert grants.inspect("api.example.test", 443).version == (2 if revoke_first else 3)


def test_concurrent_close_and_grant_always_ends_closed(grants: SandboxNetworkGrants) -> None:
    initial = grants.inspect("api.example.test", 443)
    ready = Barrier(2)

    def grant() -> None:
        ready.wait(timeout=5)
        grants.grant(
            "api.example.test",
            443,
            generation=initial.generation,
            expected_version=0,
            expires_at=120,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(grant)
        ready.wait(timeout=5)
        grants.close()
        pending.result(timeout=5)
    assert grants.inspect("api.example.test", 443).closed
    assert not grants.allows("api.example.test", 443)


def test_fresh_versions_allow_explicit_renewal_and_independent_destinations(
    grants: SandboxNetworkGrants,
    clock: FakeClock,
) -> None:
    initial = grants.inspect("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=130,
    )
    clock.now = 105
    assert grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=1,
        expires_at=135,
    )
    other = grants.inspect("api.example.test", 8443)
    assert other.version == 0
    assert grants.grant(
        "api.example.test",
        8443,
        generation=other.generation,
        expected_version=0,
        expires_at=115,
    )
    assert grants.revoke(
        "api.example.test",
        8443,
        generation=other.generation,
        expected_version=1,
    )
    assert grants.allows("api.example.test", 443)
    assert not grants.allows("api.example.test", 8443)
    clock.now = 135
    assert not grants.allows("api.example.test", 443)


def test_constructor_rejects_noncallable_clock() -> None:
    with pytest.raises(ValueError, match="clock"):
        SandboxNetworkGrants({("api.example.test", 443)}, max_duration=30, clock=None)


def test_snapshot_allowance_describes_only_inspection_time(
    grants: SandboxNetworkGrants,
    clock: FakeClock,
) -> None:
    initial = grants.inspect("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=110,
    )
    snapshot = grants.inspect("api.example.test", 443)
    assert snapshot.allowed_at_inspection
    clock.now = 110
    assert not grants.allows("api.example.test", 443)
    assert snapshot.allowed_at_inspection
    assert not grants.inspect("api.example.test", 443).allowed_at_inspection


@pytest.mark.parametrize(
    "host,alias,other",
    [
        ("192.0.2.1", "192.0.2.1", "::ffff:192.0.2.1"),
        ("::ffff:192.0.2.1", "::ffff:c000:201", "192.0.2.1"),
    ],
)
def test_mapped_ipv6_and_ipv4_grants_are_distinct(
    host: str,
    alias: str,
    other: str,
    clock: FakeClock,
) -> None:
    grants = SandboxNetworkGrants(
        {("192.0.2.1", 443), ("::ffff:192.0.2.1", 443)},
        max_duration=30,
        clock=clock,
    )
    initial = grants.inspect(host, 443)
    assert grants.grant(
        host,
        443,
        generation=initial.generation,
        expected_version=0,
        expires_at=120,
    )
    assert grants.allows(alias, 443)
    assert not grants.allows(other, 443)
    independent = grants.inspect(other, 443)
    assert independent.version == 0
    assert grants.grant(
        other,
        443,
        generation=independent.generation,
        expected_version=0,
        expires_at=115,
    )
    assert grants.revoke(alias, 443, generation=initial.generation, expected_version=1)
    assert not grants.allows(host, 443)
    assert grants.allows(other, 443)
    assert grants.inspect(other, 443).version == 1


@pytest.mark.parametrize("end_first", ["revoke", "expire"])
def test_overlapping_approvals_preserve_access_until_the_last_ends(
    grants: SandboxNetworkGrants, clock: FakeClock, end_first: str
) -> None:
    initial = grants.inspect("api.example.test", 443)
    for approval_id, deadline in [("first", 110), ("second", 120)]:
        observed = grants.inspect("api.example.test", 443)
        assert grants.grant(
            "api.example.test",
            443,
            generation=observed.generation,
            expected_version=observed.version,
            expires_at=deadline,
            approval_id=approval_id,
        )
    if end_first == "revoke":
        assert grants.revoke(
            "api.example.test",
            443,
            generation=initial.generation,
            expected_version=2,
            approval_id="first",
        )
    else:
        clock.now = 110
    remaining = grants.inspect("api.example.test", 443)
    assert remaining.version == 3
    assert remaining.expires_at == 120
    assert remaining.access_epoch == initial.access_epoch
    assert grants.allows("api.example.test", 443)
    assert not grants.grant(
        "api.example.test",
        443,
        generation=initial.generation,
        expected_version=2,
        expires_at=125,
        approval_id="first",
    )
    clock.now = 120
    ended = grants.inspect("api.example.test", 443)
    assert not ended.allowed_at_inspection
    assert ended.version == 4
    assert ended.access_epoch == initial.access_epoch + 1
    assert grants.grant(
        "api.example.test",
        443,
        generation=ended.generation,
        expected_version=ended.version,
        expires_at=130,
        approval_id="first",
    )
    assert grants.inspect("api.example.test", 443).access_epoch == ended.access_epoch


@pytest.mark.parametrize("approval_id", ["", "a" * 65, "has space", "a/b", "é", None])
def test_invalid_approval_ids_do_not_mutate(grants: SandboxNetworkGrants, approval_id) -> None:
    observed = grants.inspect("api.example.test", 443)
    for update in (grants.grant, grants.revoke):
        kwargs = {"expires_at": 120} if update == grants.grant else {}
        with pytest.raises(ValueError, match="approval_id"):
            update(
                "api.example.test",
                443,
                generation=observed.generation,
                expected_version=0,
                approval_id=approval_id,
                **kwargs,
            )
        assert grants.inspect("api.example.test", 443) == observed


def test_approval_count_is_bounded_and_slots_can_be_reused(grants: SandboxNetworkGrants) -> None:
    observed = grants.inspect("api.example.test", 443)
    for index in range(32):
        assert grants.grant(
            "api.example.test",
            443,
            generation=observed.generation,
            expected_version=index,
            expires_at=120,
            approval_id=f"approval-{index}",
        )
    with pytest.raises(ValueError, match="at most 32"):
        grants.grant(
            "api.example.test",
            443,
            generation=observed.generation,
            expected_version=32,
            expires_at=120,
            approval_id="overflow",
        )
    assert grants.inspect("api.example.test", 443).version == 32
    assert grants.revoke(
        "api.example.test",
        443,
        generation=observed.generation,
        expected_version=32,
        approval_id="approval-0",
    )
    assert grants.grant(
        "api.example.test",
        443,
        generation=observed.generation,
        expected_version=33,
        expires_at=120,
        approval_id="replacement",
    )


@pytest.mark.parametrize("read", ["allows", "inspect", "_observe"])
@pytest.mark.parametrize("update", ["grant", "revoke", "close"])
def test_clock_and_updates_overlap_under_the_same_lock(read: str, update: str) -> None:
    clock_entered, release_clock, lock_contended = Event(), Event(), Event()
    clock = FakeClock()
    grants = SandboxNetworkGrants({("api.example.test", 443)}, max_duration=30, clock=clock)
    observed = grants.inspect("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=observed.generation,
        expected_version=0,
        expires_at=110,
    )
    real_lock = Lock()

    class ObservedLock:
        def __enter__(self):
            if real_lock.locked():
                lock_contended.set()
            real_lock.acquire()

        def __exit__(self, *_):
            real_lock.release()

    def blocked_clock() -> float:
        sampled = clock.now
        if not clock_entered.is_set():
            clock_entered.set()
            assert release_clock.wait(5)
        return sampled

    grants._lock = ObservedLock()
    grants._clock = blocked_clock
    reader = getattr(grants, read)
    args = () if read == "_observe" else ("api.example.test", 443)
    writer = getattr(grants, update)
    update_args = () if update == "close" else ("api.example.test", 443)
    kwargs = (
        {}
        if update == "close"
        else {
            "generation": observed.generation,
            "expected_version": 1,
        }
    )
    if update == "grant":
        kwargs["expires_at"] = 130
    with ThreadPoolExecutor(max_workers=2) as executor:
        reading = executor.submit(reader, *args)
        try:
            assert clock_entered.wait(5)
            clock.now = 110
            writing = executor.submit(writer, *update_args, **kwargs)
            assert lock_contended.wait(5)
        finally:
            release_clock.set()
        reading.result(timeout=5)
        assert writing.result(timeout=5) is (None if update == "close" else False)
    final = grants.inspect("api.example.test", 443)
    assert not final.allowed_at_inspection
    assert final.closed is (update == "close")
    assert final.version == (1 if update == "close" else 2)


def test_bound_synchronous_reads_never_notify_or_do_io(grants: SandboxNetworkGrants) -> None:
    notify = Mock()
    grants._claim(notify)
    observed = grants.inspect("api.example.test", 443)
    assert grants.grant(
        "api.example.test",
        443,
        generation=observed.generation,
        expected_version=0,
        expires_at=120,
    )
    notify.assert_called_once_with()
    notify.reset_mock()
    assert grants.allows("API.EXAMPLE.TEST", 443)
    assert not grants.allows("api.example.test.", 443)
    assert grants.inspect("api.example.test", 443).allowed_at_inspection
    grants._observe()
    notify.assert_not_called()
