"""Credential store writes that succeed only against the metadata a caller read."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from tests.server.test_credential_store import _FakeCipher

_WRITERS = 4


def test_one_of_several_concurrent_conditional_writers_wins(db_uri: str) -> None:
    """Replicas claiming the same grant at once: exactly one claim lands, on every backend."""
    store = CredentialStore(db_uri, _FakeCipher())
    store.upsert("alice", "mcp:tracker", secret={"access_token": "a"}, metadata={"round": 0})
    for round_number in range(5):
        ready = Barrier(_WRITERS)

        def claim(writer: int, expected: int = round_number, ready: Barrier = ready) -> bool:
            ready.wait(timeout=10)
            return store.replace_if_metadata(
                "alice",
                "mcp:tracker",
                expected_metadata={"round": expected},
                metadata={"round": expected + 1, "writer": writer},
            )

        with ThreadPoolExecutor(max_workers=_WRITERS) as pool:
            results = list(pool.map(claim, range(_WRITERS)))

        assert results.count(True) == 1, results
        stored = store.get("alice", "mcp:tracker")
        assert stored is not None
        assert stored.metadata == {"round": round_number + 1, "writer": results.index(True)}
        # Each round's winner leaves metadata the next round expects.
        store.replace_if_metadata(
            "alice",
            "mcp:tracker",
            expected_metadata=stored.metadata,
            metadata={"round": round_number + 1},
        )


def test_one_of_several_concurrent_conditional_deletes_wins(db_uri: str) -> None:
    store = CredentialStore(db_uri, _FakeCipher())
    store.upsert("alice", "mcp:tracker", secret={"access_token": "a"}, metadata={"claim": "x"})
    ready = Barrier(_WRITERS)

    def drop(_writer: int) -> bool:
        ready.wait(timeout=10)
        return store.delete_if_metadata("alice", "mcp:tracker", expected_metadata={"claim": "x"})

    with ThreadPoolExecutor(max_workers=_WRITERS) as pool:
        results = list(pool.map(drop, range(_WRITERS)))

    assert results.count(True) == 1, results
    assert store.get("alice", "mcp:tracker") is None
