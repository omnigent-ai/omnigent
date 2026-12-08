"""Local filesystem implementation of ArtifactStore."""

from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath

from omnigent.stores.artifact_store import ArtifactStore

_REPLACE_MAX_ATTEMPTS = 6
_REPLACE_BASE_DELAY_S = 0.01


class LocalArtifactStore(ArtifactStore):
    """
    Stores binary blobs as flat files under a local directory.

    The ``storage_location`` is a filesystem path used as the root
    directory.  Layout::

        storage_location/
            <key1>
            nested/key2
            ...

    Keys use forward slashes as separators and are mapped to the
    native OS path on disk.  Traversal sequences (``..``) and
    backslashes are rejected; a post-resolution containment check
    ensures the resolved path stays within the root even if symlinks
    are involved.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the local artifact store.

        Creates the root directory if it does not exist.

        :param storage_location: Filesystem path to the root
            directory, e.g. ``"/data/artifacts"``.
        """
        super().__init__(storage_location)
        self._root = Path(storage_location)
        self._root.mkdir(parents=True, exist_ok=True)
        self._resolved_root = self._root.resolve()
        self._locks_guard = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _resolve(self, key: str) -> Path:
        """
        Map *key* (forward-slash separated) to an absolute
        filesystem path.

        :param key: Forward-slash-separated artifact key,
            e.g. ``"agents/agent_abc123/bundle.tar.gz"``.
        :returns: The resolved absolute :class:`Path`.
        :raises ValueError: If the key is empty, contains
            traversal sequences (``..``), backslashes, or
            resolves outside the root directory.
        """
        parts = PurePosixPath(key).parts
        if (
            not parts
            or ".." in parts
            or "\\" in key
            or PurePosixPath(key).is_absolute()
            or PureWindowsPath(key).is_absolute()
        ):
            raise ValueError(f"invalid artifact key: {key!r}")

        # Resolve parent directory rather than the leaf file directly so
        # concurrent os.replace() calls on Windows cannot cause Path.resolve()
        # on the leaf to return a transient non-canonical path spelling.
        parent = (
            (self._root / Path(*parts[:-1])).resolve()
            if len(parts) > 1
            else self._resolved_root
        )
        if not parent.is_relative_to(self._resolved_root):
            raise ValueError(f"artifact key escapes root directory: {key!r}")
        target = parent / parts[-1]
        if target.is_symlink() and not target.resolve().is_relative_to(self._resolved_root):
            raise ValueError(f"artifact key escapes root directory: {key!r}")
        return target

    # ── ArtifactStore interface ──────────────────────────────

    def put(self, key: str, data: bytes) -> None:
        """
        Write bytes to a file under the root directory.

        Creates intermediate directories as needed. Overwrites the file
        if it already exists. Writes to a sibling temp file first and
        ``os.replace``s it into place: a concurrent :meth:`get` of the
        same key (e.g. a re-``put`` of a builtin/managed agent racing an
        in-flight cache load of the same bundle) always observes either
        the old complete content or the new complete content, never a
        truncated read from a plain overwrite-in-place.

        :param key: Forward-slash-separated artifact key,
            e.g. ``"agents/agent_abc123/bundle.tar.gz"``.
        :param data: Raw bytes to write.
        """
        path = self._resolve(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock_for(key):
            tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                tmp_path.write_bytes(data)
                for attempt in range(_REPLACE_MAX_ATTEMPTS):
                    try:
                        os.replace(tmp_path, path)
                        break
                    except PermissionError:
                        if attempt + 1 >= _REPLACE_MAX_ATTEMPTS:
                            raise
                        time.sleep(_REPLACE_BASE_DELAY_S * (2**attempt))
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise

    def get(self, key: str) -> bytes:
        """
        Read bytes from a file under the root directory.

        :param key: Forward-slash-separated artifact key,
            e.g. ``"agents/agent_abc123/bundle.tar.gz"``.
        :returns: The raw bytes of the file.
        :raises KeyError: If no file exists at the resolved path.
        """
        path = self._resolve(key)
        if not path.exists():
            raise KeyError(key)
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise KeyError(key) from exc

    def delete(self, key: str) -> None:
        """
        Remove a file under the root directory. No-op if the file
        does not exist.

        :param key: Forward-slash-separated artifact key,
            e.g. ``"agents/agent_abc123/bundle.tar.gz"``.
        """
        path = self._resolve(key)
        if path.exists():
            path.unlink()

    def exists(self, key: str) -> bool:
        """
        Check whether a file exists under the root directory.

        :param key: Forward-slash-separated artifact key,
            e.g. ``"agents/agent_abc123/bundle.tar.gz"``.
        :returns: ``True`` if the file exists, ``False`` otherwise.
        """
        return self._resolve(key).exists()
