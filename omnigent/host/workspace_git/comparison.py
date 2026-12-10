"""Comparing revisions a person typed: the merge base of a base and a head, compared with the head.

The head is the working copy or a commit. Every revision is checked before Git sees it, and Git
only reads: names are resolved with ``rev-parse --verify --end-of-options``, and listings use the
same commands, limits and safeguards as the working-copy comparison.
"""

from __future__ import annotations

import atexit
import os
import tempfile
from pathlib import Path

from connectrpc.code import Code
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    COMPARISON_FIELD_BASE,
    COMPARISON_FIELD_BOTH,
    COMPARISON_FIELD_HEAD,
    COMPARISON_KIND_REVISIONS,
    COMPARISON_PROBLEM_BASE_NOT_FOUND,
    COMPARISON_PROBLEM_GIT_FAILED,
    COMPARISON_PROBLEM_HEAD_NOT_FOUND,
    COMPARISON_PROBLEM_INVALID_REVISION,
    COMPARISON_PROBLEM_NO_COMMITS,
    COMPARISON_PROBLEM_NO_COMMON_HISTORY,
    COMPARISON_PROBLEM_NOT_A_REPOSITORY,
    BranchCommit,
    ChangedFile,
    ComparisonField,
    ListBranchCommitsRequest,
    ListBranchCommitsResponse,
    ListRepositoryRefsRequest,
    ListRepositoryRefsResponse,
    WorkingCopyBase,
)
from omnigent.host.workspace_git.runner import (
    LISTING_OUTPUT_BYTES,
    CheckedRepository,
    Deadline,
    GitError,
    GitProblem,
    GitRepository,
    check_revision,
    checked_or_discovered,
    is_object_name,
)
from omnigent.host.workspace_git.working_copy import (
    COMPARISON_ERRORS,
    LISTING_DEADLINE_S,
    ComparisonBase,
    ComparisonUnavailableError,
    UnlistedFile,
    WorkingCopyChanges,
    as_unavailable,
    connect_error,
    count_lines,
    default_branch,
    first_line,
    list_changes,
    mark_base_objects,
    mark_committed_objects,
    mark_filtered,
    parse_raw_diff,
    run_allowing_absent,
    unrepresentable_names,
    verify_commit,
)

# Git's empty tree, in SHA-1 and SHA-256 repositories. As a base it shows a root commit's whole
# tree as added.
EMPTY_TREES = (
    "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
    "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321",
)
MAXIMUM_REFS = 1_000
MAXIMUM_BRANCH_COMMITS = 200
# Remote HEADs a ref listing may skip while still filling its limit; one per remote.
_REMOTE_HEAD_ALLOWANCE = 64
# Each commit is a record and then its body, both ended by NUL: Git's output never has a NUL
# inside a message, so a separator in a subject or body stays part of it.
_LOG_FORMAT = "--format=%H%x1f%P%x1f%at%x1f%an%x1f%s%x00%b"
_LOG_FORMAT_WITHOUT_BODIES = "--format=%H%x1f%P%x1f%at%x1f%an%x1f%s%x00"
# A commit message's body past this many bytes is cut, so a long one never fills the listing;
# the cut one ends in an ellipsis, within the limit.
MAXIMUM_COMMIT_BODY_BYTES = 4096
_BODY_CUT_MARK = "…"


def _checked_revision(text: str, field: ComparisonField) -> str | None:
    """The trimmed revision, or None when it is empty.

    :raises ComparisonUnavailableError: INVALID_REVISION for a control character or anything
        :func:`check_revision` refuses, so Git never sees it.
    """
    revision = text.strip()
    if not revision:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in revision):
        raise ComparisonUnavailableError(COMPARISON_PROBLEM_INVALID_REVISION, field=field)
    try:
        check_revision(revision)
    except GitError:
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_INVALID_REVISION, field=field
        ) from None
    return revision


async def resolve_revisions(
    repository: GitRepository, base_revision: str, head_revision: str, deadline: Deadline
) -> ComparisonBase:
    """Resolve a base and head as typed, and their merge base.

    An empty base means the default branch, else HEAD; an empty head means the working copy.

    :raises ComparisonUnavailableError: for an invalid, unknown or unrelated revision.
    """
    base_text = _checked_revision(base_revision, COMPARISON_FIELD_BASE)
    head_text = _checked_revision(head_revision, COMPARISON_FIELD_HEAD)
    if base_text in EMPTY_TREES and head_text is not None:
        return await _against_empty_tree(repository, base_text, head_text, deadline)
    if base_text is None:
        found = await default_branch(repository, deadline)
        base_resolved, base_display = found if found is not None else ("HEAD", "HEAD")
    else:
        base_resolved = base_display = base_text
    if head_text is None:
        head_commit = await verify_commit(repository, "HEAD", deadline)
        if head_commit is None:
            raise ComparisonUnavailableError(COMPARISON_PROBLEM_NO_COMMITS)
    else:
        head_commit = await verify_commit(repository, head_text, deadline)
    base_commit = await verify_commit(repository, base_resolved, deadline)
    if base_commit is None and head_commit is None:
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_BASE_NOT_FOUND, field=COMPARISON_FIELD_BOTH
        )
    if base_commit is None:
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_BASE_NOT_FOUND, field=COMPARISON_FIELD_BASE
        )
    if head_commit is None:
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_HEAD_NOT_FOUND, field=COMPARISON_FIELD_HEAD
        )
    output = await run_allowing_absent(
        repository, ["merge-base", "--end-of-options", base_commit, head_commit], deadline
    )
    if output is None:
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_NO_COMMON_HISTORY, field=COMPARISON_FIELD_BOTH
        )
    merge_base = first_line(output)
    if not is_object_name(merge_base):
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_GIT_FAILED,
            detail=f"git merge-base printed an unexpected result: {merge_base}",
        )
    return ComparisonBase(
        kind=COMPARISON_KIND_REVISIONS,
        head=head_commit,
        base=merge_base,
        reference=base_display,
        reference_commit=base_commit,
        base_display=base_display,
        head_display=head_text or "",
        head_is_working_copy=head_text is None,
    )


async def _against_empty_tree(
    repository: GitRepository, empty_tree: str, head_text: str, deadline: Deadline
) -> ComparisonBase:
    """A root commit compared with the empty tree, so everything in it is added."""
    head_commit = await verify_commit(repository, head_text, deadline)
    if head_commit is None:
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_HEAD_NOT_FOUND, field=COMPARISON_FIELD_HEAD
        )
    # The other hash format's empty tree can't be compared with this repository's commits.
    if len(head_commit) != len(empty_tree):
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_BASE_NOT_FOUND, field=COMPARISON_FIELD_BASE
        )
    # Any other head would show its whole tree as added.
    if not await _is_root_commit(repository, head_commit, deadline):
        raise ComparisonUnavailableError(
            COMPARISON_PROBLEM_BASE_NOT_FOUND, field=COMPARISON_FIELD_BASE
        )
    return ComparisonBase(
        kind=COMPARISON_KIND_REVISIONS,
        head=head_commit,
        base=empty_tree,
        reference=empty_tree,
        reference_commit=empty_tree,
        base_display=empty_tree,
        head_display=head_text,
        head_is_working_copy=False,
    )


async def _is_root_commit(repository: GitRepository, commit: str, deadline: Deadline) -> bool:
    """Whether ``commit`` has no parent, read from its raw object.

    A shallow clone's boundary commit names its parent in the object, though the clone hides it.
    """
    object_text = (
        await repository.run(
            ["cat-file", "commit", commit], deadline=deadline, stdout_bytes=LISTING_OUTPUT_BYTES
        )
    ).decode("utf-8", "replace")
    for line in object_text.splitlines():
        if not line:
            break
        if line.startswith("parent "):
            return False
    return True


_order_file: Path | None = None


def git_order() -> str:
    """``-O`` with an empty file this host owns: Git's own order, whatever ``diff.orderFile``."""
    global _order_file
    if _order_file is None or not _order_file.exists():
        descriptor, name = tempfile.mkstemp(prefix="omnigent-diff-order-")
        os.close(descriptor)
        _order_file = Path(name)
        atexit.register(_order_file.unlink, missing_ok=True)
    return f"-O{_order_file}"


async def committed_changes(
    repository: GitRepository, base: str, head: str, deadline: Deadline
) -> tuple[list[ChangedFile], list[UnlistedFile]]:
    """The files that differ between two commits beneath the folder, in Git's order.

    :returns: Their entries, and the files whose names weren't UTF-8.
    """
    output = await repository.run(
        [
            "diff",
            "--raw",
            "-z",
            "--no-abbrev",
            "--no-renames",
            "--ignore-submodules=dirty",
            "--relative",
            git_order(),
            "--end-of-options",
            base,
            head,
            "--",
            ".",
        ],
        deadline=deadline,
        stdout_bytes=LISTING_OUTPUT_BYTES,
    )
    return parse_raw_diff(output, committed_head=True)


async def list_revision_changes(
    repository: GitRepository, base: ComparisonBase, deadline: Deadline
) -> WorkingCopyChanges:
    """The files that differ from the merge base.

    For a working-copy head, exactly as the working-copy comparison lists them; for a committed
    head, the tracked files that differ between the two commits, with each file's blob there.
    """
    if base.head_is_working_copy:
        return await list_changes(repository, base, deadline)
    entries, unlisted = await committed_changes(repository, base.base, base.head, deadline)
    await mark_base_objects(repository, entries, deadline)
    await mark_committed_objects(repository, entries, deadline)
    await mark_filtered(repository, entries, deadline)
    await count_lines(
        repository,
        entries,
        deadline,
        lambda paths: [
            "diff",
            "--numstat",
            "-z",
            "--no-renames",
            "--ignore-submodules=dirty",
            "--relative",
            "--end-of-options",
            base.base,
            base.head,
            "--",
            *paths,
        ],
    )
    entries.sort(key=lambda entry: entry.path)
    return WorkingCopyChanges(
        base=base, files=entries, unrepresentable_names=unrepresentable_names(unlisted)
    )


def _is_remote_head(full_name: str, symbolic_target: str) -> bool:
    """Whether a ref is a remote's HEAD: a symbolic ref directly under a remote.

    A branch or tag merely ending in ``/HEAD`` is an ordinary ref.
    """
    if not full_name.startswith("refs/remotes/") or not symbolic_target:
        return False
    remainder = full_name.removeprefix("refs/remotes/")
    return remainder.partition("/")[2] == "HEAD"


def _usable_refs(output: str, requested: int) -> tuple[list[str], bool]:
    """The short names from a listing that asked Git for ``requested`` refs, and if more exist."""
    listed: list[tuple[str, str, str]] = []
    for line in output.splitlines():
        fields = line.split("\0")
        if len(fields) < 2:
            continue
        listed.append((fields[0], fields[1], fields[2] if len(fields) > 2 else ""))
    # Git stopped at the count asked for, so there may be more than were listed.
    limited = len(listed) >= requested
    names = [
        short for full, short, symbolic in listed if short and not _is_remote_head(full, symbolic)
    ]
    truncated = len(names) > MAXIMUM_REFS or limited
    return names[:MAXIMUM_REFS], truncated


async def list_repository_refs(
    root: Path, _request: ListRepositoryRefsRequest, checked: CheckedRepository = None
) -> ListRepositoryRefsResponse:
    """Branch and tag short names, local branches first, and the default branch's name.

    :param checked: The repository a folder check already found at ``root``, reused as is.
    :raises ConnectError: FAILED_PRECONDITION outside a repository.
    """
    deadline = Deadline(LISTING_DEADLINE_S)
    try:
        repository = await checked_or_discovered(root, deadline, checked)
        if repository is None:
            raise ConnectError(Code.FAILED_PRECONDITION, "The workspace isn't in a Git repository")
        requested = MAXIMUM_REFS + 1 + _REMOTE_HEAD_ALLOWANCE
        output = await repository.run(
            [
                "for-each-ref",
                f"--count={requested}",
                "--format=%(refname)%00%(refname:short)%00%(symref)",
                "--",
                "refs/heads",
                "refs/remotes",
                "refs/tags",
            ],
            deadline=deadline,
            stdout_bytes=LISTING_OUTPUT_BYTES,
        )
        names, truncated = _usable_refs(output.decode("utf-8", "replace"), requested)
        default = await default_branch(repository, deadline)
    except GitError as error:
        raise connect_error(error) from error
    return ListRepositoryRefsResponse(
        refs=names,
        truncated=truncated,
        default_branch_ref=default[1] if default is not None else "",
    )


def _commit_body(text: str) -> str:
    """A message's body, trimmed, and cut at a character within the body limit."""
    body = text.strip("\n").rstrip()
    encoded = body.encode("utf-8")
    if len(encoded) <= MAXIMUM_COMMIT_BODY_BYTES:
        return body
    budget = MAXIMUM_COMMIT_BODY_BYTES - len(_BODY_CUT_MARK.encode("utf-8"))
    # A character cut in two at the budget is left out whole.
    return encoded[:budget].decode("utf-8", "ignore").rstrip() + _BODY_CUT_MARK


def _parse_commits(output: bytes) -> list[BranchCommit]:
    """Commits from ``log -z`` output in :data:`_LOG_FORMAT`; malformed records are skipped."""
    commits: list[BranchCommit] = []
    chunks = output.decode("utf-8", "replace").split("\0")
    for record, body_text in zip(chunks[::2], [*chunks[1::2], ""], strict=False):
        fields = record.lstrip("\n").split("\x1f", 4)
        if len(fields) < 4 or not is_object_name(fields[0]):
            continue
        object_name, parents, time_text, author_name = fields[:4]
        subject = fields[4] if len(fields) > 4 else ""
        body = _commit_body(body_text)
        commits.append(
            BranchCommit(
                object=object_name,
                subject=subject,
                author_name=author_name,
                author_time_unix=int(time_text) if time_text.isdigit() else 0,
                root=not parents.strip(),
                body=body,
            )
        )
    return commits


async def _log_commits(
    repository: GitRepository, base: str, head: str, deadline: Deadline
) -> bytes:
    """``git log`` of the commits ``head`` has beyond ``base``, with their bodies when they fit."""

    async def log(log_format: str) -> bytes:
        return await repository.run(
            [
                "log",
                "-z",
                f"--max-count={MAXIMUM_BRANCH_COMMITS + 1}",
                log_format,
                "--end-of-options",
                head,
                f"^{base}",
                "--",
            ],
            deadline=deadline,
            stdout_bytes=LISTING_OUTPUT_BYTES,
        )

    try:
        return await log(_LOG_FORMAT)
    except GitError as error:
        if error.problem is not GitProblem.OUTPUT_TOO_LARGE:
            raise
    # Messages too long to list together still leave their subjects to show.
    return await log(_LOG_FORMAT_WITHOUT_BODIES)


async def list_branch_commits(
    root: Path,
    request: ListBranchCommitsRequest,
    checked: CheckedRepository = None,
    *,
    workspace: Path | None = None,
) -> ListBranchCommitsResponse:
    """The commits a head (HEAD when empty) has past its merge base with the base, newest first.

    A base that can't be compared answers with its reason in ``base.unavailable``. With
    working-copy snapshots on, HEAD's list also carries the working copy as a commit above it.

    :param checked: The repository a folder check already found at ``root``, reused as is.
    :param workspace: The workspace the request reads; defaults to ``root``.
    """
    deadline = Deadline(LISTING_DEADLINE_S)
    try:
        repository = await checked_or_discovered(root, deadline, checked)
        if repository is None:
            raise ComparisonUnavailableError(COMPARISON_PROBLEM_NOT_A_REPOSITORY)
        comparison = await resolve_revisions(
            repository, request.base_revision, request.head_revision or "HEAD", deadline
        )
        output = await _log_commits(repository, comparison.base, comparison.head, deadline)
        commits = _parse_commits(output)
        truncated = len(commits) > MAXIMUM_BRANCH_COMMITS
        commits = commits[:MAXIMUM_BRANCH_COMMITS]
        # A root commit is listed as such only when its object really has no parent.
        for commit in commits:
            if commit.root:
                commit.root = await _is_root_commit(repository, commit.object, deadline)
    except COMPARISON_ERRORS as error:
        return ListBranchCommitsResponse(
            base=WorkingCopyBase(unavailable=as_unavailable(error).to_message())
        )
    response = ListBranchCommitsResponse(
        base=comparison.to_message(), commits=commits, truncated=truncated
    )
    # Only a client that asks: no other caller would read it, so none pays for a capture.
    if request.include_working_copy and request.head_revision in ("", "HEAD"):
        from omnigent.host.workspace_git.snapshot_comparison import working_copy_entry

        entry = await working_copy_entry(repository, comparison.head, workspace or root)
        if entry is not None:
            response.working_copy.CopyFrom(entry)
    return response
