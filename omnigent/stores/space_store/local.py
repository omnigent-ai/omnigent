"""Local filesystem implementation of :class:`~omnigent.stores.space_store.SpaceStore`.

Layout under ``storage_location`` (by default ``<data_dir>/spaces``)::

    spaces/<id>/space.json        # metadata, replaced atomically on rename
    spaces/<id>/files/...          # the space's SpaceFiles scope
    owners/<owner key>/head.json    # the owner's first and newest marker segments
    owners/<owner key>/sNNNNNNNN/<id>  # empty marker: which spaces a user owns
    users/<user key>/...             # one user's SpaceFiles scope (shelf, per-space folders)
    .tmp/                            # staging for atomic writes; never listed
    .trash/                          # deleted scopes, removed a bounded amount at a time
    .retained/<id>/                  # trashed spaces, kept until their restore window passes
                                     #   (trash.json names it); see trash() and purge_trash()
    .creating/<id>                   # a create in progress; cleaned up if it stopped
    .locks/<owner key>.lock          # held while one process changes an owner's head

Owner and user keys are SHA-256 prefixes of the user ID and, for an account with a
registration, that registration, so any ID is a safe directory name and a username
registered again starts with nothing. Owner markers fill numbered segments of about
:data:`_OWNER_SEGMENT_SIZE` in creation order (the space's metadata names its
segment), and ``head.json`` names the first and newest segments, so a page of a user's
spaces reads at most two segments, however many spaces the user has. Every change of a
head happens under that owner's lock file, so processes sharing the directory never undo
each other's. Reading a page
repairs the index: a marker whose space is gone is removed, and so is an emptied
segment before the newest.

A create-only write stages the file in ``.tmp`` and hard-links it into place,
which fails when the target exists and never exposes a partly written file, so
the data directory must support hard links.
"""

from __future__ import annotations

import contextlib
import hashlib
import heapq
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

from filelock import FileLock, Timeout

from omnigent.stores.space_store import (
    MAX_FILE_BYTES,
    MAX_OWNED_PAGE_SIZE,
    SPACE_ID_PATTERN,
    CapacityExceeded,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    Space,
    SpaceFiles,
    SpaceStore,
    validate_relative_path,
)

# Any store's ID form is read; this store creates 32 hex digits.
_SPACE_ID = SPACE_ID_PATTERN
_OWNER_SEGMENT = re.compile(r"s[0-9]{8}")
_OWNER_SEGMENT_SIZE = 1000
# How long a remover waits for another to finish with the same record before leaving it.
_EXCLUSIVE_WAIT_S = 5
# Lock files behind SpaceFiles.exclusive; two names in one stripe just wait for each other.
_LOCK_STRIPES = 1024
# The stripe lock files each thread holds, with how deeply.
_HELD_STRIPES = threading.local()
# A page cursor: the segment, and the last space ID read in it (none: start of the segment).
_OWNER_CURSOR = re.compile(rf"({_OWNER_SEGMENT.pattern})/((?:{SPACE_ID_PATTERN.pattern})?)")
_METADATA_FILE = "space.json"
_OWNER_HEAD = "head.json"
_METADATA_KIND = "omnigent.space.v1"
# A space directory without metadata this old is left over from an interrupted creation.
_TRASH_ENTRIES_PER_CALL = 2000
# Trashed spaces a purge step reads the names of, and the marker a trashed space keeps.
_PURGE_ENTRIES_PER_CALL = 64
_RETAINED = ".retained"
_TRASH_MARK = "trash.json"
_ORPHAN_AGE_S = 60 * 60
# Creation notes looked at per cleanup step (each create and each start runs one).
_SWEEP_NOTES_PER_STEP = 32
# Missing owner segments one retirement skips before recording how far it got.
_HEAD_PROBES_PER_CALL = 8


def _user_key(user_id: str, registration: str | None = None) -> str:
    # A JSON array keeps the parts apart whatever characters a user ID holds.
    parts = [user_id] if registration is None else [user_id, registration]
    material = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _reject_nonfinite(value: str) -> None:
    raise ValueError(f"Non-finite JSON number {value}")


def _encode(value: dict) -> bytes:
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidInput("Expected a finite JSON object") from exc
    encoded = raw.encode("utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        raise CapacityExceeded("Space file exceeds its size limit")
    return encoded


def _staged(tmp_dir: Path, data: bytes) -> str:
    """Write *data* to a new file in *tmp_dir* and return its path."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(tmp_dir), prefix="stage-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return tmp


def _replace_file(tmp_dir: Path, target: Path, value: dict) -> None:
    """Write *target* atomically, replacing any previous content."""
    tmp = _staged(tmp_dir, _encode(value))
    try:
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


_log = logging.getLogger(__name__)


def _trash_until(directory: Path) -> float | None:
    """When a trashed space's restore window ends, or ``None`` if it has no readable marker."""
    try:
        raw = json.loads((directory / _TRASH_MARK).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    until = raw.get("until") if isinstance(raw, dict) else None
    if isinstance(until, bool) or not isinstance(until, int | float):
        return None
    return float(until)


def _drain_trash(trash: Path, budget: int | None = None) -> int:
    """Remove files and directories from *trash*, looking at no more than *budget* directory
    entries; how many went.

    Deleting moves things into the trash in one rename, so they disappear at once; their
    files then go a bounded number at a time, on later deletions and starts, so one request
    never removes a large tree. Entries are read one at a time and the first directory met is
    entered, so a huge directory costs no more than the budget; what went is gone, so the next
    call carries on where the tree still has entries.
    """
    budget = _TRASH_ENTRIES_PER_CALL if budget is None else budget
    top = str(trash)
    # The directories entered so far, from the top: an emptied one is removed and its parent
    # read again, which now starts past it.
    path = [top]
    removed = examined = 0
    while path and examined < budget:
        child = None
        try:
            with os.scandir(path[-1]) as entries:
                for entry in entries:
                    examined += 1
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        is_dir = False
                    if is_dir:
                        child = entry.path
                        break
                    with contextlib.suppress(OSError):
                        os.unlink(entry.path)
                    removed += 1
                    if examined >= budget:
                        return removed
        except (FileNotFoundError, NotADirectoryError):
            path.pop()
            continue
        if child is not None:
            path.append(child)
            continue
        if len(path) == 1:
            return removed  # The trash itself is empty.
        examined += 1
        with contextlib.suppress(OSError):
            os.rmdir(path[-1])
            removed += 1
        path.pop()
    return removed


# How long a create or listing waits for another process's owner-index update.
_OWNER_INDEX_WAIT_S = 30


class LocalSpaceFiles(SpaceFiles):
    """Create-only JSON files under one directory (see module docstring)."""

    def __init__(self, root: Path, tmp_dir: Path, *, create_root: bool = True) -> None:
        """
        :param root: The scope's directory.
        :param tmp_dir: Staging directory on the same file system.
        :param create_root: Create *root* on first write, as for a user's scope.
            ``False`` for a space's scope, which exists while the space does: a
            write racing its deletion must not bring the directory back.
        """
        self._root = root
        self._tmp_dir = tmp_dir
        self._create_root = create_root

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        # Lock files sit beside the store's staging directory. The key is the scope's path
        # within the store, not its absolute path, so stores opened through different
        # paths to the same directory (a symlink, another mount point) share each lock.
        # Locks are striped over a fixed set of files so they don't pile up per record.
        store_root = self._tmp_dir.parent
        scope = os.path.relpath(self._root, store_root)
        digest = hashlib.sha256(f"{scope}\n{name}".encode()).digest()
        stripe = int.from_bytes(digest[:4], "big") % _LOCK_STRIPES
        locks = store_root / ".locks"
        locks.mkdir(parents=True, exist_ok=True)
        path = str(locks / f"x{stripe:04d}.lock")
        # Nested locks of this thread can land on one stripe; the outer hold covers them
        # rather than waiting on itself.
        held = _HELD_STRIPES.__dict__.setdefault("paths", {})
        if held.get(path):
            held[path] += 1
            try:
                yield True
            finally:
                held[path] -= 1
            return
        lock = FileLock(path, timeout=_EXCLUSIVE_WAIT_S)
        try:
            lock.acquire()
        except Timeout:
            yield False
            return
        held[path] = 1
        try:
            yield True
        finally:
            held.pop(path, None)
            lock.release()

    def _missing_scope(self) -> NotFound:
        if self._create_root:
            return NotFound("Space directory not found")
        return NotFound("Space not found")

    def _resolve(self, path: str) -> Path:
        target = self._root.joinpath(*validate_relative_path(path))
        # A symlink inside the scope must not lead out of it.
        if not target.resolve().is_relative_to(self._root.resolve()):
            raise InvalidInput("Space file path escapes its scope")
        return target

    def read_json(self, path: str) -> dict:
        target = self._resolve(path)
        try:
            with target.open("rb") as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
        except (FileNotFoundError, NotADirectoryError):
            raise NotFound("Space file not found") from None
        except IsADirectoryError:
            raise CorruptData("Expected a space file, found a directory") from None
        if len(raw) > MAX_FILE_BYTES:
            raise CorruptData("Space file exceeds its size limit")
        try:
            value = json.loads(raw, parse_constant=_reject_nonfinite)
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise CorruptData("Space file is not valid JSON") from exc
        if not isinstance(value, dict):
            raise CorruptData("Space file must hold a JSON object")
        return value

    def create_json(self, path: str, value: dict) -> None:
        target = self._resolve(path)
        if not self._root.is_dir():
            raise self._missing_scope()
        if not target.parent.is_dir():
            raise NotFound("Space directory not found")
        tmp = _staged(self._tmp_dir, _encode(value))
        try:
            # A link into a directory a deletion moved away fails here.
            os.link(tmp, target)
        except FileExistsError:
            raise Conflict("Space file already exists", reason="already_exists") from None
        except (FileNotFoundError, NotADirectoryError):
            if not self._root.is_dir():
                raise self._missing_scope() from None
            raise NotFound("Space directory not found") from None
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    supports_delete = True

    def delete_tree(self, path: str) -> None:
        target = self._resolve(path)
        trash = self._tmp_dir.parent / ".trash" / f"tree-{uuid.uuid4().hex}"
        trash.parent.mkdir(parents=True, exist_ok=True)
        # Moved out in one rename, so readers never see a partly removed directory.
        try:
            os.replace(target, trash)
        except (FileNotFoundError, NotADirectoryError):
            return
        _drain_trash(trash.parent)

    def list_paths(self, path: str) -> list[str]:
        target = self._resolve(path)
        try:
            with os.scandir(target) as entries:
                return sorted(entry.name for entry in entries)
        except (FileNotFoundError, NotADirectoryError):
            raise NotFound("Space directory not found") from None

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        # One pass over the directory, keeping only the next *limit* names: memory stays
        # bounded by the page. The file system reads the directory to seek, so the space
        # code lists only directories it keeps small (an index's live generations, a cleanup
        # queue segment, a user's few top-level folders); anything that grows is numbered and
        # read by number instead. A database store seeks with its index.
        target = self._resolve(path)
        try:
            with os.scandir(target) as entries:
                wanted = heapq.nsmallest(
                    limit + 1,
                    (entry.name for entry in entries if after is None or entry.name > after),
                )
        except (FileNotFoundError, NotADirectoryError):
            raise NotFound("Space directory not found") from None
        return wanted[:limit], len(wanted) > limit

    def mkdirs(self, path: str) -> None:
        self._resolve(path)
        if self._create_root:
            self._root.mkdir(parents=True, exist_ok=True)
        # One level at a time below the root, never with ``parents``: if a deletion moves
        # the scope away meanwhile, the next level fails instead of recreating it.
        current = self._root
        for part in validate_relative_path(path):
            current = current / part
            try:
                current.mkdir(exist_ok=True)
            except FileNotFoundError:
                raise self._missing_scope() from None
            except (FileExistsError, NotADirectoryError):
                # mkdir also reports FileExistsError for a directory that a deletion moved away
                # after os.mkdir saw it; only something still there that is no directory is in
                # the way.
                if current.is_dir():
                    continue
                if not current.exists():
                    raise self._missing_scope() from None
                raise InvalidInput("A space file is in the way of that directory") from None


class LocalSpaceStore(SpaceStore):
    """Spaces as JSON files under a local directory (see module docstring)."""

    def __init__(
        self, storage_location: str, *, maintain: bool = True, read_only: bool = False
    ) -> None:
        """
        :param storage_location: The root directory, e.g.
            ``"/home/alice/.omnigent/spaces"``; created if missing.
        :param maintain: Create the root and run a cleanup step now. ``False`` for a server
            with spaces off, which only notes deleted accounts' cleanups: it touches
            nothing until something is written.
        :param read_only: Reads repair nothing: owner pages leave stale index entries and
            emptied segments as they are. For tools that only inspect a server's spaces.
        """
        super().__init__(storage_location)
        self._root = Path(storage_location)
        self._read_only = read_only
        self._tmp_dir = self._root / ".tmp"
        # Renames read and rewrite the metadata file, and a deletion moves it away;
        # serialize them in this process.
        self._metadata_lock = threading.Lock()
        # With the owner's lock file, serializes changes to an owner's head (_owner_index).
        self._owner_lock = threading.Lock()
        if maintain:
            self._root.mkdir(parents=True, exist_ok=True)
            self._sweep()

    def _sweep(self) -> None:
        """One bounded step of cleanup: some of the trash, and spaces whose creation
        stopped before their metadata was written.

        A create notes itself in ``.creating`` first and clears the note once the space is
        complete, so only those notes are looked at, at most :data:`_SWEEP_NOTES_PER_STEP`
        of them, never the whole ``spaces`` directory.
        """
        _drain_trash(self._root / ".trash")
        cutoff = time.time() - _ORPHAN_AGE_S
        try:
            notes = os.scandir(self._root / ".creating")
        except FileNotFoundError:
            return
        with notes:
            for examined, note in enumerate(notes):
                if examined >= _SWEEP_NOTES_PER_STEP:
                    break
                with contextlib.suppress(OSError):
                    if note.stat().st_mtime >= cutoff:
                        continue  # Maybe a create still in progress.
                    if _SPACE_ID.fullmatch(note.name) is not None:
                        try:
                            self._finish_interrupted_create(note.name)
                        except Conflict:
                            # Its owner index is busy: the note stays for a later sweep, and
                            # the call this sweep follows (which already committed) succeeds.
                            continue
                    os.unlink(note.path)

    def _finish_interrupted_create(self, space_id: str) -> None:
        """Remove what a create that stopped before its owner marker left behind.

        A create returns only after its marker exists, so a space without one was never
        handed to anyone; kept, it would be missing from owner pages and account cleanup.
        """
        directory = self._space_dir(space_id)
        if not directory.is_dir():
            return
        try:
            found = self._read_record(space_id)
        except CorruptData:
            found = None
        if found is not None:
            space, segment = found
            owner_dir = self._owner_dir(space.owner_id, space.owner_registration)
            with self._owner_index(owner_dir):
                if (owner_dir / segment / space_id).exists():
                    return  # Complete; only clearing its note failed.
                self._detach_orphan(directory)
            return
        self._detach_orphan(directory)

    def _detach_orphan(self, directory: Path) -> None:
        trash = self._root / ".trash" / f"orphan-{uuid.uuid4().hex}"
        trash.parent.mkdir(parents=True, exist_ok=True)
        os.replace(directory, trash)

    def _space_dir(self, space_id: str) -> Path:
        return self._root / "spaces" / space_id

    def _owner_dir(self, owner_id: str, registration: str | None = None) -> Path:
        return self._root / "owners" / _user_key(owner_id, registration)

    def _read_metadata(self, space_id: str) -> Space | None:
        found = self._read_record(space_id)
        return found[0] if found is not None else None

    def _read_record(self, space_id: str) -> tuple[Space, str] | None:
        """The space and the owner segment holding its marker."""
        if not isinstance(space_id, str) or _SPACE_ID.fullmatch(space_id) is None:
            return None
        return self._parse_record(space_id, self._space_dir(space_id))

    def _parse_record(self, space_id: str, directory: Path) -> tuple[Space, str] | None:
        """The metadata in *directory* (a space's own, or a trashed one's) and its segment."""
        files = LocalSpaceFiles(directory, self._tmp_dir)
        try:
            raw = files.read_json(_METADATA_FILE)
        except NotFound:
            return None
        owner, name, created_at = raw.get("owner_id"), raw.get("name"), raw.get("created_at")
        segment, registration = raw.get("owner_segment"), raw.get("owner_registration")
        if (
            raw.get("kind") != _METADATA_KIND
            or raw.get("id") != space_id
            or not isinstance(owner, str)
            or not isinstance(name, str)
            or not isinstance(created_at, int | float)
            or not isinstance(segment, str)
            or _OWNER_SEGMENT.fullmatch(segment) is None
            or not (registration is None or isinstance(registration, str))
        ):
            raise CorruptData("Invalid space metadata")
        space = Space(
            id=space_id,
            owner_id=owner,
            name=name,
            created_at=float(created_at),
            owner_registration=registration,
        )
        return space, segment

    @staticmethod
    def _metadata(space: Space, segment: str) -> dict:
        return {
            "kind": _METADATA_KIND,
            "id": space.id,
            "owner_id": space.owner_id,
            "name": space.name,
            "created_at": space.created_at,
            "owner_segment": segment,
            "owner_registration": space.owner_registration,
        }

    def _new_id(self) -> str:
        """A new space's ID; a subclass may name spaces differently within the contract."""
        return uuid.uuid4().hex

    @staticmethod
    def _segment_name(number: int) -> str:
        return f"s{number:08d}"

    def _read_head(self, owner_dir: Path) -> tuple[int, int]:
        """The owner's first and newest segment numbers; ``(0, 0)`` for a new owner."""
        try:
            raw = json.loads((owner_dir / _OWNER_HEAD).read_text())
        except FileNotFoundError:
            return 0, 0
        except (OSError, ValueError) as exc:
            raise CorruptData("Invalid space owner index") from exc
        first, last = raw.get("first") if isinstance(raw, dict) else None, None
        if isinstance(raw, dict):
            last = raw.get("last")
        if type(first) is not int or type(last) is not int or not 0 <= first <= last:
            raise CorruptData("Invalid space owner index")
        return first, last

    @contextlib.contextmanager
    def _retained_lock(self) -> Iterator[None]:
        """Holds the store's trashed-space area for a trash, restore or purge, across every
        process and store instance sharing the directory, so each revalidates what it found."""
        locks = self._root / ".locks"
        locks.mkdir(parents=True, exist_ok=True)
        lock = FileLock(str(locks / "retained.lock"), timeout=_OWNER_INDEX_WAIT_S)
        try:
            lock.acquire()
        except Timeout:
            raise Conflict("The space trash is busy; try again", reason="busy") from None
        try:
            yield
        finally:
            lock.release()

    @contextlib.contextmanager
    def _owner_index(self, owner_dir: Path) -> Iterator[None]:
        """Hold *owner_dir*'s head for a read-modify-write, in this process and across others
        sharing the directory."""
        locks = self._root / ".locks"
        locks.mkdir(exist_ok=True)
        with self._owner_lock:
            lock = FileLock(str(locks / f"{owner_dir.name}.lock"), timeout=_OWNER_INDEX_WAIT_S)
            try:
                lock.acquire()
            except Timeout:
                # Another process holds it: the caller's retryable busy answer, not a failure.
                raise Conflict("The space owner index is busy; try again", reason="busy") from None
            try:
                yield
            finally:
                lock.release()

    def _write_head(self, owner_dir: Path, first: int, last: int) -> None:
        owner_dir.mkdir(parents=True, exist_ok=True)
        _replace_file(self._tmp_dir, owner_dir / _OWNER_HEAD, {"first": first, "last": last})

    def _segment_with_room(self, owner_dir: Path) -> str:
        first, last = self._read_head(owner_dir)
        newest = self._segment_name(last)
        try:
            used = len(os.listdir(owner_dir / newest))
        except FileNotFoundError:
            used = 0
        if used < _OWNER_SEGMENT_SIZE:
            if not (owner_dir / _OWNER_HEAD).exists():
                self._write_head(owner_dir, first, last)
            return newest
        self._write_head(owner_dir, first, last + 1)
        return self._segment_name(last + 1)

    def create(self, owner_id: str, name: str, *, owner_registration: str | None = None) -> Space:
        space = Space(
            id=self._new_id(),
            owner_id=owner_id,
            name=name,
            created_at=time.time(),
            owner_registration=owner_registration,
        )
        owner_dir = self._owner_dir(owner_id, owner_registration)
        # Noted first, so a create that stops before its metadata is found and cleaned up
        # without listing every space (see _sweep).
        note = self._root / ".creating" / space.id
        note.parent.mkdir(parents=True, exist_ok=True)
        note.touch()
        with self._owner_index(owner_dir):
            segment = self._segment_with_room(owner_dir)
            (owner_dir / segment).mkdir(parents=True, exist_ok=True)
            directory = self._space_dir(space.id)
            (directory / "files").mkdir(parents=True)
            _replace_file(
                self._tmp_dir, directory / _METADATA_FILE, self._metadata(space, segment)
            )
            (owner_dir / segment / space.id).touch()
        with contextlib.suppress(OSError):
            note.unlink()
        self._sweep()
        return space

    def get(self, space_id: str) -> Space | None:
        return self._read_metadata(space_id)

    def _drop_empty_segment(self, owner_dir: Path, segment: str) -> None:
        """Remove an emptied segment before the newest, moving the first one on past it."""
        with self._owner_index(owner_dir):
            first, last = self._read_head(owner_dir)
            number = int(segment[1:])
            if number >= last:
                return
            try:
                (owner_dir / segment).rmdir()
            except FileNotFoundError:
                pass
            except OSError:
                return  # A space was added to it meanwhile.
            if number == first:
                # At most _HEAD_PROBES_PER_CALL missing segments are skipped per call, and the
                # head records how far this got: a later page starting at a missing first
                # segment finds it empty and moves the head on again.
                following = first + 1
                probes = 0
                while (
                    following < last
                    and probes < _HEAD_PROBES_PER_CALL
                    and not (owner_dir / self._segment_name(following)).exists()
                ):
                    following += 1
                    probes += 1
                self._write_head(owner_dir, following, last)

    def list_owned_page(
        self,
        owner_id: str,
        *,
        limit: int,
        after: str | None = None,
        owner_registration: str | None = None,
    ) -> tuple[list[Space], str | None]:
        if type(limit) is not int or not 1 <= limit <= MAX_OWNED_PAGE_SIZE:
            raise InvalidInput(f"limit must be an integer in 1..{MAX_OWNED_PAGE_SIZE}")
        owner_dir = self._owner_dir(owner_id, owner_registration)
        first, last = self._read_head(owner_dir)
        start_number, start_id = first, ""
        if after is not None:
            match = _OWNER_CURSOR.fullmatch(after) if isinstance(after, str) else None
            if match is None:
                raise InvalidInput("Invalid cursor")
            start_number, start_id = max(int(match.group(1)[1:]), first), match.group(2)
            if int(match.group(1)[1:]) < first:
                start_id = ""
        owned: list[Space] = []
        # Markers can outlive a deletion that stopped half-way; they cost a read but no slot,
        # and are removed as they are found.
        reads_left = 2 * limit
        # Bounded work per page: at most two segments listed and 2 * limit metadata reads;
        # a page can come back short or empty and still continue.
        for number in range(start_number, min(start_number + 2, last + 1)):
            segment = self._segment_name(number)
            try:
                names = sorted(
                    n for n in os.listdir(owner_dir / segment) if _SPACE_ID.fullmatch(n)
                )
            except FileNotFoundError:
                names = []
            last_read = start_id if number == start_number else ""
            if last_read:
                names = [n for n in names if n > last_read]
            elif not names and not self._read_only:
                self._drop_empty_segment(owner_dir, segment)
            for space_id in names:
                if len(owned) == limit or reads_left == 0:
                    return owned, f"{segment}/{last_read}"
                reads_left -= 1
                last_read = space_id
                space = self._read_metadata(space_id)
                if (
                    space is not None
                    and space.owner_id == owner_id
                    and space.owner_registration == owner_registration
                ):
                    owned.append(space)
                elif not self._read_only:
                    self._drop_stale_marker(
                        owner_dir, segment, space_id, owner_id, owner_registration
                    )
            if number < last and (len(owned) == limit or reads_left == 0 or number > start_number):
                return owned, f"{self._segment_name(number + 1)}/"
        return owned, None

    def rename(self, space_id: str, name: str) -> Space | None:
        with self._metadata_lock:
            found = self._read_record(space_id)
            if found is None:
                return None
            current, segment = found
            renamed = Space(
                current.id, current.owner_id, name, current.created_at, current.owner_registration
            )
            try:
                _replace_file(
                    self._tmp_dir,
                    self._space_dir(space_id) / _METADATA_FILE,
                    self._metadata(renamed, segment),
                )
            except (FileNotFoundError, NotADirectoryError):
                # Deleted by another process between the read and the write.
                return None
            return renamed

    def delete(self, space_id: str) -> bool:
        # Moving the directory out first makes the space disappear at once;
        # removing its files can then take as long as it needs.
        trash = self._root / ".trash" / f"{space_id}-{uuid.uuid4().hex}"
        with self._metadata_lock:
            found = self._read_record(space_id)
            if found is None:
                return False
            space, segment = found
            trash.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(self._space_dir(space_id), trash)
            except FileNotFoundError:
                return False
        owner_dir = self._owner_dir(space.owner_id, space.owner_registration)
        with contextlib.suppress(FileNotFoundError):
            (owner_dir / segment / space_id).unlink()
        # The delete has committed: a busy owner index only puts off retiring the emptied
        # segment, which a later delete or page does, rather than failing a done delete.
        with contextlib.suppress(OSError, Conflict):
            if not os.listdir(owner_dir / segment):
                self._drop_empty_segment(owner_dir, segment)
        self._empty_trash()
        return True

    supports_restore = True

    @property
    def _retained_root(self) -> Path:
        return self._root / _RETAINED

    def trash(self, space_id: str, *, keep_until: float) -> bool:
        # Like delete(), but the space's directory moves to .retained/ with its window's end
        # written in it, so restore() can put it back until purge_trash() removes it.
        with self._metadata_lock, self._retained_lock():
            found = self._read_record(space_id)
            if found is None:
                return False
            space, segment = found
            directory = self._space_dir(space_id)
            # Written before the move: a retained space always has its window.
            _replace_file(self._tmp_dir, directory / _TRASH_MARK, {"until": keep_until})
            self._retained_root.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(directory, self._retained_root / space_id)
            except FileNotFoundError:
                return False
        owner_dir = self._owner_dir(space.owner_id, space.owner_registration)
        self._unlist_trashed(owner_dir, segment, space_id)
        # As in delete(): a busy owner index only puts off retiring the emptied segment.
        with contextlib.suppress(OSError, Conflict):
            if not os.listdir(owner_dir / segment):
                self._drop_empty_segment(owner_dir, segment)
        return True

    def _unlist_trashed(self, owner_dir: Path, segment: str, space_id: str) -> None:
        """Removes a trashed space's owner-index marker, unless a restore has put the space back
        meanwhile (it holds the same owner lock while it does)."""
        try:
            with self._owner_index(owner_dir):
                if self._space_dir(space_id).exists():
                    return
                with contextlib.suppress(FileNotFoundError):
                    (owner_dir / segment / space_id).unlink()
        except Conflict:
            # Busy: the marker stays, and a listing removes it as stale once the space is trashed.
            return

    def _trashed_record(self, space_id: str, now: float) -> tuple[Space, str] | None:
        if not isinstance(space_id, str) or _SPACE_ID.fullmatch(space_id) is None:
            return None
        retained = self._retained_root / space_id
        until = _trash_until(retained)
        if until is None or until <= now:
            return None
        return self._parse_record(space_id, retained)

    def retained(self, space_id: str) -> bool:
        return (
            _SPACE_ID.fullmatch(space_id) is not None and (self._retained_root / space_id).is_dir()
        )

    def owns_trashed(self, owner_id: str, *, owner_registration: str | None = None) -> bool:
        try:
            with os.scandir(self._retained_root) as entries:
                for examined, entry in enumerate(entries):
                    if examined >= _PURGE_ENTRIES_PER_CALL:
                        # More than a bounded look covers: assume one may be theirs.
                        return True
                    if _SPACE_ID.fullmatch(entry.name) is None:
                        continue
                    until = _trash_until(Path(entry.path))
                    if until is None or until <= time.time():
                        continue
                    try:
                        record = self._parse_record(entry.name, Path(entry.path))
                    except CorruptData:
                        continue
                    if (
                        record is not None
                        and record[0].owner_id == owner_id
                        and (record[0].owner_registration == owner_registration)
                    ):
                        return True
        except FileNotFoundError:
            return False
        return False

    def trashed(self, space_id: str) -> Space | None:
        found = self._trashed_record(space_id, time.time())
        return found[0] if found is not None else None

    def _drop_stale_marker(
        self, owner_dir: Path, segment: str, space_id: str, owner_id: str, registration: str | None
    ) -> None:
        """Removes an owner-index marker whose space is gone. Checked under the owner's lock,
        which a restore holds while it puts the space back, so a space being restored is never
        taken for a stale marker."""
        try:
            with self._owner_index(owner_dir):
                current = self._read_metadata(space_id)
                if (
                    current is not None
                    and current.owner_id == owner_id
                    and current.owner_registration == registration
                ):
                    return
                with contextlib.suppress(FileNotFoundError):
                    (owner_dir / segment / space_id).unlink()
        except Conflict:
            # Busy with another change to the owner's index: the marker waits for a later page.
            return

    def _restorable_segment(self, owner_dir: Path, space: Space, segment: str) -> str:
        """The segment a restored space is listed under: its own if that has room, else the
        newest segment with room. Rewrites the space's metadata when it moves."""
        try:
            used = len(os.listdir(owner_dir / segment))
        except FileNotFoundError:
            used = 0
        if used < _OWNER_SEGMENT_SIZE:
            return segment
        moved = self._segment_with_room(owner_dir)
        _replace_file(
            self._tmp_dir,
            self._retained_root / space.id / _METADATA_FILE,
            self._metadata(space, moved),
        )
        return moved

    def restore(self, space_id: str) -> Space | None:
        with self._metadata_lock, self._retained_lock():
            found = self._trashed_record(space_id, time.time())
            if found is None:
                return None
            space, segment = found
            live = self._space_dir(space_id)
            if live.exists():
                return None
            owner_dir = self._owner_dir(space.owner_id, space.owner_registration)
            # Held across the marker and the move, so a listing never sees one without the other.
            with self._owner_index(owner_dir):
                segment = self._restorable_segment(owner_dir, space, segment)
                self._index_space(owner_dir, segment, space_id)
                try:
                    os.replace(self._retained_root / space_id, live)
                except OSError:
                    # Purged meanwhile.
                    with contextlib.suppress(FileNotFoundError):
                        (owner_dir / segment / space_id).unlink()
                    return None
        with contextlib.suppress(OSError):
            os.unlink(live / _TRASH_MARK)
        return space

    def _index_space(self, owner_dir: Path, segment: str, space_id: str) -> None:
        """Lists *space_id* under the owner's *segment*, widening the owner's head if needed."""
        number = int(segment[1:])
        first, last = self._read_head(owner_dir)
        if number < first:
            self._write_head(owner_dir, number, last)
        elif number > last:
            self._write_head(owner_dir, first, number)
        (owner_dir / segment).mkdir(parents=True, exist_ok=True)
        (owner_dir / segment / space_id).touch()

    def purge_trash(
        self,
        *,
        now: float,
        before_purge: Callable[[str], None] | None = None,
        limit: int = 8,
    ) -> list[Space]:
        purged: list[Space] = []
        with self._metadata_lock, self._retained_lock():
            try:
                with os.scandir(self._retained_root) as entries:
                    names = []
                    for examined, entry in enumerate(entries):
                        if examined >= _PURGE_ENTRIES_PER_CALL:
                            break
                        if _SPACE_ID.fullmatch(entry.name) is not None:
                            names.append(entry.name)
            except FileNotFoundError:
                return purged
            for space_id in names:
                if len(purged) >= limit:
                    break
                retained = self._retained_root / space_id
                until = _trash_until(retained)
                if until is not None and until > now:
                    continue
                try:
                    record = self._parse_record(space_id, retained)
                except CorruptData:
                    # Unreadable metadata: its files still go, with nothing to report.
                    record = None
                # Sharing is dropped while the space stays in .retained, under the lock, so a
                # refusal leaves it there to retry; only then does it go to the disposable trash.
                if before_purge is not None:
                    try:
                        before_purge(space_id)
                    except Exception:  # noqa: BLE001 - kept, and tried again on a later call
                        _log.warning(
                            "could not drop a trashed space's sharing; keeping it", exc_info=True
                        )
                        continue
                trash = self._root / ".trash" / f"{space_id}-{uuid.uuid4().hex}"
                trash.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(retained, trash)
                except FileNotFoundError:
                    continue
                if record is not None:
                    purged.append(record[0])
        self._empty_trash()
        return purged

    def _empty_trash(self) -> None:
        _drain_trash(self._root / ".trash")

    def space_files(self, space_id: str) -> SpaceFiles:
        if _SPACE_ID.fullmatch(space_id) is None:
            raise NotFound("Space not found")
        return LocalSpaceFiles(
            self._space_dir(space_id) / "files", self._tmp_dir, create_root=False
        )

    def _user_dir(self, user_id: str, registration: str | None = None) -> Path:
        return self._root / "users" / _user_key(user_id, registration)

    def user_files(self, user_id: str, *, owner_registration: str | None = None) -> SpaceFiles:
        return LocalSpaceFiles(self._user_dir(user_id, owner_registration), self._tmp_dir)

    def delete_user_files(self, user_id: str, *, owner_registration: str | None = None) -> None:
        key = _user_key(user_id, owner_registration)
        trash = self._root / ".trash" / f"user-{key}-{uuid.uuid4().hex}"
        trash.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(self._user_dir(user_id, owner_registration), trash)
        except FileNotFoundError:
            return
        self._empty_trash()
