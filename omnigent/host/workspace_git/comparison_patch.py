"""The patch between two commits of a comparison, streamed one file at a time in pages.

The files are the ones the listing names for those commits beneath the session's folder,
and Git runs from that folder with ``--relative``, as the listing does, so nothing outside
it is diffed. Git's output is untrusted: it is split only at file headers, and each header
must be the next expected file's, or the call fails and the client reads files one by one.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from connectrpc.code import Code
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    CHANGE_STATUS_TYPE_CHANGED,
    ChangedFile,
    FilePatch,
    PatchPage,
    ReadComparisonPatchRequest,
    ReadComparisonPatchResponse,
)
from omnigent.host.workspace_git import comparison
from omnigent.host.workspace_git.comparison import git_order
from omnigent.host.workspace_git.files import is_inside
from omnigent.host.workspace_git.runner import (
    CheckedRepository,
    Deadline,
    GitError,
    GitRepository,
    checked_or_discovered,
    failure,
    is_object_name,
)
from omnigent.host.workspace_git.working_copy import (
    DEFAULT_MAXIMUM_READ_BYTES,
    LISTING_DEADLINE_S,
    ComparisonUnavailableError,
    argument_batches,
    connect_error,
    object_sizes,
)

# A page's patch bytes, and one file's bytes and lines, at most.
PAGE_BYTES = 16 * 1024 * 1024
FILE_PATCH_BYTES = 2 * 1024 * 1024
FILE_PATCH_LINES = 50_000
MAXIMUM_PATHS = 1_000
# Pathspec arguments per Git call, under Windows' 32 KiB command line.
ARGUMENT_BUDGET_BYTES = 24 * 1024
# Output a page reads at most, discarded oversized files included, before it ends early.
_PAGE_OUTPUT_BYTES = 256 * 1024 * 1024

_HEADER_START = b"diff --git "
# Pinned so the user's configuration can't change the format the header check expects.
_CONFIGURATION = ("core.quotePath=false",)


class _PageFull(Exception):
    """The page holds all it may: Git is stopped, and the next page starts after it."""


class _Mismatch(Exception):
    """Git wrote something other than the next expected file's patch."""


def _quoted(name: bytes) -> bytes:
    """``name`` as a patch header writes it with ``core.quotePath=false``."""
    escapes = {7: b"\\a", 8: b"\\b", 9: b"\\t", 10: b"\\n", 11: b"\\v", 12: b"\\f", 13: b"\\r"}
    if not any(byte < 0x20 or byte in (0x22, 0x5C, 0x7F) for byte in name):
        return name
    quoted = bytearray(b'"')
    for byte in name:
        if byte in escapes:
            quoted += escapes[byte]
        elif byte in (0x22, 0x5C):
            quoted += b"\\" + bytes([byte])
        elif byte < 0x20 or byte == 0x7F:
            quoted += b"\\%03o" % byte
        else:
            quoted.append(byte)
    return bytes(quoted + b'"')


def expected_header(path: str | bytes) -> bytes:
    """The ``diff --git`` line Git writes for ``path``, with no renames."""
    name = path.encode() if isinstance(path, str) else path
    return _HEADER_START + _quoted(b"a/" + name) + b" " + _quoted(b"b/" + name) + b"\n"


@dataclass
class _Splitter:
    """Splits one Git call's patch into files, checking each header against ``expected``.

    Completed files go to ``files``; the page stops once they reach ``page_bytes``, or once
    the page's Git output passes ``_PAGE_OUTPUT_BYTES``. ``received`` carries that count
    over the page's batches.
    """

    expected: Sequence[str]
    type_changed: frozenset[str]
    page_bytes: int
    page_used: int
    received: int = 0
    # Files the page holds from its earlier batches; a page always holds at least one.
    earlier_files: int = 0
    # Headers of files outside the batch a pathspec of it also matches, as `x` matches `x/y`:
    # their blocks are dropped here, and their own batch sends them if they're listed.
    descendant_headers: frozenset[bytes] = frozenset()
    # Files sent too large without asking Git, as a blob in them is past the read limit.
    oversized: frozenset[str] = frozenset()
    files: list[FilePatch] = field(default_factory=list)
    _next: int = 0
    _path: str | None = None
    _blocks: int = 0
    _block: bytearray = field(default_factory=bytearray)
    _lines: int = 0
    _too_large: bool = False
    _carry: bytes = b""
    _line_start: bool = True
    _dropping: bool = False

    def feed(self, chunk: bytes) -> None:
        self.received += len(chunk)
        data = self._carry + chunk
        self._carry = b""
        position = 0
        while position < len(data):
            if self._line_start and len(data) - position < len(_HEADER_START):
                if _HEADER_START.startswith(data[position:]):
                    self._carry = data[position:]  # it may be a header: wait for more
                    break
            if self._line_start and data.startswith(_HEADER_START, position):
                end = data.find(b"\n", position)
                if end < 0:
                    if len(data) - position > 4 * ARGUMENT_BUDGET_BYTES:
                        raise _Mismatch
                    self._carry = data[position:]
                    break
                self._header(data[position : end + 1])
                position = end + 1
                continue
            if self._path is None and not self._dropping:
                raise _Mismatch  # output before the first header
            end = data.find(b"\n", position)
            stop = len(data) if end < 0 else end + 1
            self._append(data[position:stop], ended=end >= 0)
            self._line_start = end >= 0
            position = stop
        if self.received > _PAGE_OUTPUT_BYTES:
            # The file under way goes to the next page, unless it's the page's only one.
            if not self.files and not self.earlier_files:
                self._end_file(force=True)
            raise _PageFull

    def finish(self) -> None:
        """Git exited: the last file ends, and files it wrote nothing for are empty."""
        if self._carry:
            if self._path is None and not self._dropping:
                raise _Mismatch
            self._append(self._carry, ended=False)
            self._carry = b""
        self._end_file()
        while self._next < len(self.expected):
            self._skip()

    def _header(self, line: bytes) -> None:
        if (
            self._path is not None
            and self._path in self.type_changed
            and self._blocks == 1
            and line == expected_header(self._path)
        ):
            self._blocks = 2  # a type change: the old entry's removal, then the new one
            self._append(line, ended=True)
            return
        self._end_file()
        self._dropping = False
        if line in self.descendant_headers:
            self._dropping = True  # another batch's file, matched by a folder's old name
            return
        # Files Git wrote nothing for, e.g. a whitespace change with -w, come back empty.
        while self._next < len(self.expected) and line != expected_header(
            self.expected[self._next]
        ):
            self._skip()
        if self._next == len(self.expected):
            raise _Mismatch
        self._path = self.expected[self._next]
        self._next += 1
        self._blocks = 1
        self._append(line, ended=True)

    def _skip(self) -> None:
        """The next expected file has no block: Git wasn't asked for it, or wrote nothing."""
        path = self.expected[self._next]
        self._emit(FilePatch(path=path, too_large=path in self.oversized))
        self._next += 1

    def _append(self, data: bytes, *, ended: bool) -> None:
        if self._too_large or self._dropping:
            return
        self._block += data
        self._lines += ended
        if len(self._block) > FILE_PATCH_BYTES or self._lines > FILE_PATCH_LINES:
            self._too_large = True
            self._block = bytearray()  # the rest of this file is discarded as it arrives

    def _end_file(self, *, force: bool = False) -> None:
        if self._path is None:
            return
        patch = FilePatch(path=self._path, too_large=self._too_large or force)
        if not patch.too_large:
            patch.patch = bytes(self._block)
        self._path, self._block, self._lines, self._too_large = None, bytearray(), 0, False
        self._emit(patch)

    def _emit(self, patch: FilePatch) -> None:
        if self.files or self.earlier_files:
            if self.page_used + len(patch.patch) > self.page_bytes:
                raise _PageFull
        self.page_used += len(patch.patch)
        self.files.append(patch)


def _diff_arguments(
    base: str, head: str, paths: Sequence[str], *, ignore_whitespace: bool
) -> list[str]:
    return [
        "diff",
        "--patch",
        "--no-renames",
        "--no-color",
        "--unified=3",
        "--ignore-submodules=dirty",
        "--submodule=short",
        git_order(),
        "--relative",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        *(["--ignore-all-space"] if ignore_whitespace else []),
        "--end-of-options",
        base,
        head,
        "--",
        *paths,
    ]


async def _require_commits(repository: GitRepository, deadline: Deadline, *names: str) -> None:
    output = await repository.run(
        ["cat-file", "--batch-check=%(objecttype)"],
        deadline=deadline,
        stdin="".join(f"{name}^{{commit}}\n" for name in names).encode(),
    )
    if output.split(b"\n")[: len(names)] != [b"commit"] * len(names):
        raise ConnectError(Code.NOT_FOUND, "This clone doesn't have both commits")


def folder_matches(
    listed: Iterable[str], unlisted: Iterable[bytes] = ()
) -> Callable[[Sequence[str]], dict[str, list[bytes]]]:
    """For a batch, the changed files beneath each of its paths, which Git's pathspec matches.

    The listing is walked once. Only files with a listed ancestor are indexed, as when a file
    was replaced by a folder of its name, so the index is usually empty. ``unlisted`` are the
    names the listing leaves out as not UTF-8: Git matches those too.
    """
    paths = list(listed)
    present = set(paths)
    beneath: dict[str, list[bytes]] = {}
    for name in [path.encode() for path in paths] + list(unlisted):
        parts = name.split(b"/")
        for depth in range(1, len(parts)):
            try:
                ancestor = b"/".join(parts[:depth]).decode()
            except UnicodeDecodeError:
                break  # no listed path names this folder or one inside it
            if ancestor in present:
                beneath.setdefault(ancestor, []).append(name)

    def matches(batch: Sequence[str]) -> dict[str, list[bytes]]:
        return {path: beneath[path] for path in batch if path in beneath}

    return matches


async def _oversized(
    repository: GitRepository,
    batch: Sequence[str],
    beneath: dict[str, list[bytes]],
    objects: dict[bytes, tuple[str, ...]],
    deadline: Deadline,
) -> frozenset[str]:
    """The batch's files whose blobs, or those of files beneath them, pass the read limit.

    The repository's attributes can make Git load and diff any blob, so Git is never asked for
    these. Each path's pathspec matches the files beneath it too.
    """
    blobs = {
        path: [blob for name in (path.encode(), *beneath.get(path, ())) for blob in objects[name]]
        for path in batch
    }
    sizes = await object_sizes(
        repository, sorted({blob for group in blobs.values() for blob in group}), deadline
    )
    return frozenset(
        path
        for path, group in blobs.items()
        if any((sizes.get(blob) or 0) > DEFAULT_MAXIMUM_READ_BYTES for blob in group)
    )


def _objects(entry: ChangedFile) -> tuple[str, ...]:
    return tuple(name for name in (entry.base_object, entry.committed.object) if name)


def _matched_name(path: str, field_name: str) -> str:
    """``path`` as the listing would name it; a name with a way out of the folder is refused."""
    if not is_inside(path):
        raise ConnectError(Code.INVALID_ARGUMENT, f"{field_name}: name a file beneath the folder")
    return path


def _selected(listed: Sequence[str], request: ReadComparisonPatchRequest) -> list[str]:
    """The listed files the request asks for, after its cursor, in Git's order."""
    wanted = {_matched_name(path, "paths") for path in request.paths}
    start = 0
    if request.start_after:
        cursor = _matched_name(request.start_after, "start_after")
        if cursor not in listed:
            raise ConnectError(
                Code.INVALID_ARGUMENT, "start_after isn't a file of this comparison"
            )
        start = listed.index(cursor) + 1
    return [path for path in listed[start:] if not wanted or path in wanted]


async def read_comparison_patch(
    root: Path, request: ReadComparisonPatchRequest, checked: CheckedRepository = None
) -> AsyncGenerator[ReadComparisonPatchResponse]:
    """Stream the comparison's patch for the files after the cursor, one page's worth.

    :param checked: The repository a folder check already found at ``root``, reused as is.
    :raises ConnectError: INVALID_ARGUMENT for a malformed name, path or cursor; NOT_FOUND
        when the clone lacks a commit; FAILED_PRECONDITION for a snapshot no longer kept, or
        output that isn't the listed files' patch.
    """
    if not (is_object_name(request.base) and is_object_name(request.head)):
        raise ConnectError(Code.INVALID_ARGUMENT, "base and head must be full commit names")
    if len(request.paths) > MAXIMUM_PATHS:
        raise ConnectError(Code.INVALID_ARGUMENT, f"At most {MAXIMUM_PATHS} paths")
    page_bytes = min(request.maximum_bytes or PAGE_BYTES, PAGE_BYTES)
    deadline = Deadline(LISTING_DEADLINE_S)
    # Imported here: the snapshot comparison builds on the working-copy module too.
    from omnigent.host.workspace_git.snapshot_comparison import snapshot_reader

    files: list[FilePatch] = []
    remaining = False
    try:
        repository = await checked_or_discovered(root, deadline, checked)
        if repository is None:
            raise ConnectError(Code.FAILED_PRECONDITION, "The workspace isn't in a Git repository")
        # A snapshot head lives in the host's store, seen from the same folder.
        repository = await snapshot_reader(repository, request.head, deadline) or repository
        await _require_commits(repository, deadline, request.base, request.head)
        entries, unlisted = await comparison.committed_changes(
            repository, request.base, request.head, deadline
        )
        listed = [entry.path for entry in entries]
        type_changed = frozenset(
            entry.path for entry in entries if entry.status == CHANGE_STATUS_TYPE_CHANGED
        )
        selected = _selected(listed, request)
        if any(len(path.encode()) + 1 > ARGUMENT_BUDGET_BYTES for path in selected):
            raise ConnectError(Code.INVALID_ARGUMENT, "A path is too long to compare")
        page_used = received = 0
        matched_beneath = folder_matches(listed, (file.name for file in unlisted))
        objects = {entry.path.encode(): _objects(entry) for entry in entries}
        objects.update((file.name, file.objects) for file in unlisted)
        # Git's pathspec for `x` would select a crafted `x/../y` too, which no check covers.
        leaving = {file.name for file in unlisted if file.leaves_folder}
        if any(name in leaving for names in matched_beneath(selected).values() for name in names):
            raise ConnectError(
                Code.FAILED_PRECONDITION, "A file asked for has a crafted name beneath it"
            )
        for batch in argument_batches(selected, ARGUMENT_BUDGET_BYTES):
            beneath = matched_beneath(batch)
            asked = {path.encode() for path in batch}
            descendants = {name for names in beneath.values() for name in names} - asked
            oversized = await _oversized(repository, batch, beneath, objects, deadline)
            splitter = _Splitter(
                batch,
                type_changed,
                page_bytes,
                page_used,
                received,
                len(files),
                frozenset(expected_header(name) for name in descendants),
                oversized,
            )
            pathspecs = [path for path in batch if path not in oversized]
            full = False
            output = None
            try:
                # With no pathspecs, Git would diff every file.
                if pathspecs:
                    output = await repository.run_unchecked(
                        _diff_arguments(
                            request.base,
                            request.head,
                            pathspecs,
                            ignore_whitespace=request.ignore_whitespace,
                        ),
                        deadline=deadline,
                        stdout_bytes=_PAGE_OUTPUT_BYTES + 1,
                        stdout_sink=splitter.feed,
                        configuration=_CONFIGURATION,
                    )
            except _PageFull:
                full = True
            else:
                if output is not None and not output.success:
                    raise failure(output, "diff")
                try:
                    splitter.finish()
                except _PageFull:
                    full = True
            files += splitter.files
            page_used, received = splitter.page_used, splitter.received
            if full:
                if not files:
                    raise ConnectError(Code.UNAVAILABLE, "Git's patch was too large to page")
                remaining = files[-1].path != selected[-1]
                break
    except _Mismatch:
        raise ConnectError(
            Code.FAILED_PRECONDITION, "Git's patch didn't match the comparison's files"
        ) from None
    except ComparisonUnavailableError as error:
        raise ConnectError(Code.FAILED_PRECONDITION, "The comparison can't be listed") from error
    except GitError as error:
        raise connect_error(error) from error
    for patch in files:
        yield ReadComparisonPatchResponse(file=patch)
    cursor = files[-1].path if remaining else ""
    yield ReadComparisonPatchResponse(page=PatchPage(next_start_after=cursor))
