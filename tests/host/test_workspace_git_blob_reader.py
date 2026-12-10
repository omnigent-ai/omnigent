"""Base-file reads through one long-lived ``git cat-file --batch-command`` per repository.

Every read must answer exactly as the spawning path does, refusals included. The process's
replies are checked against what was asked; a stand-in process plays a Git that answers
wrongly, crashes or never answers.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import shutil
import signal
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1.workspace_pb2 import ReadBaseFileRequest
from omnigent.host.workspace_git import blob_reader, runner, working_copy
from omnigent.host.workspace_git.runner import Deadline, GitRepository
from tests._helpers.polling import poll_until_async
from tests.host.test_workspace_git_runner import _git, _repository


@pytest.fixture(autouse=True)
async def fresh_readers() -> AsyncIterator[None]:
    """Each test starts with no process, no guard and Git's version unread."""
    blob_reader._batch_command = None
    yield
    await blob_reader.close_all()
    blob_reader._registries.clear()
    blob_reader._batch_command = None


class Started:
    """Every Git child the host starts, and the batch processes among them."""

    def __init__(self) -> None:
        self.argvs: list[list[str]] = []
        self.processes: list[runner.OwnedProcess] = []
        self.written: list[bytes] = []

    @property
    def batch(self) -> list[runner.OwnedProcess]:
        return [
            process
            for argv, process in zip(self.argvs, self.processes, strict=True)
            if "--batch-command" in argv or _STAND_IN_MARK in argv
        ]

    def running(self) -> list[runner.OwnedProcess]:
        return [process for process in self.batch if process.returncode is None]


_STAND_IN_MARK = "--stand-in"


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> Started:
    record = Started()
    real_start = runner.start_owned_process

    async def start(argv: Any, **kwargs: Any) -> runner.OwnedProcess:
        process = await real_start(argv, **kwargs)
        record.argvs.append(list(argv))
        record.processes.append(process)
        if process.stdin is not None:
            real_write = process.stdin.write

            def write(data: bytes) -> None:
                record.written.append(data)
                real_write(data)

            process.stdin.write = write  # type: ignore[method-assign]
        return process

    monkeypatch.setattr(runner, "start_owned_process", start)
    return record


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _object(root: Path, revision: str) -> str:
    return _git(root, "rev-parse", revision).strip()


async def _answer(root: Path, request: ReadBaseFileRequest) -> tuple[Any, ...]:
    """What a read answers: its metadata and bytes, or its refusal's code and message."""
    try:
        responses = [
            response async for response in working_copy.read_base_file(root, request, None)
        ]
    except ConnectError as error:
        return ("refused", error.code, error.message)
    metadata = responses[0].metadata
    return (
        "read",
        metadata.size,
        metadata.truncated,
        metadata.encoding,
        metadata.content_type,
        b"".join(response.data for response in responses),
    )


def _spawning_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(blob_reader, "read_blob", none)


# ── The identical-answer matrix ───────────────────────────────────────────────


def _matrix_repository(root: Path) -> dict[str, Any]:
    """A repository holding every kind of entry the matrix reads, and its names."""
    _repository(root)
    (root / "b.txt").write_text("b\n")
    (root / "binary.dat").write_bytes(b"\xff\xfe\x00")
    (root / "empty.txt").write_bytes(b"")
    (root / "link").symlink_to("a.txt")
    (root / "big.txt").write_text("x" * 5_000)
    (root / "dir").mkdir()
    (root / "dir" / "inner.txt").write_text("inner\n")
    for name in ("trail ", "trail", " lead", "two  spaces", "ta\tb:colon.txt", "ünï.md"):
        (root / name).write_text(f"{name!r}\n")
    (root / "sub").mkdir()
    (root / "sub" / "f.txt").write_text("in sub\n")
    gone = root / "gone.txt"
    gone.write_text("a blob this clone loses\n")
    commit = _commit_all(root, "matrix")
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},module")
    _git(root, "commit", "-q", "-m", "submodule")
    with_module = _object(root, "HEAD")
    # The tree still names gone.txt's blob; the clone no longer has it.
    gone_blob = _object(root, f"{commit}:gone.txt")
    (root / ".git" / "objects" / gone_blob[:2] / gone_blob[2:]).unlink()
    return {"commit": commit, "with_module": with_module, "gone": gone_blob}


_MATRIX = [
    "text",
    "binary",
    "empty",
    "a-symlink",
    "over-the-limit",
    "another-blob-at-the-path",
    "another-blob-and-the-requested-one-absent",
    "the-path's-blob-absent-from-the-clone",
    "missing-path",
    "a-tree",
    "a-submodule-entry",
    "trailing-space",
    "the-same-name-trimmed",
    "leading-space",
    "two-spaces",
    "tab-and-colon",
    "non-ascii",
    "a-subdirectory-session",
]


def _matrix_request(root: Path, names: dict[str, Any], case: str) -> tuple[Path, Any]:
    commit = names["commit"]

    def at(path: str, **fields: Any) -> ReadBaseFileRequest:
        blob = fields.pop("object", None) or _object(root, f"{commit}:{path}")
        return ReadBaseFileRequest(commit=commit, path=path, object=blob, **fields)

    match case:
        case "text":
            return root, at("a.txt")
        case "binary":
            return root, at("binary.dat")
        case "empty":
            return root, at("empty.txt")
        case "a-symlink":
            return root, at("link")
        case "over-the-limit":
            return root, at("big.txt", maximum_bytes=1_000)
        case "another-blob-at-the-path":
            return root, at("a.txt", object=_object(root, f"{commit}:b.txt"))
        case "another-blob-and-the-requested-one-absent":
            return root, at("a.txt", object="f" * 40)
        case "the-path's-blob-absent-from-the-clone":
            return root, at("gone.txt", object=names["gone"])
        case "missing-path":
            return root, at("absent.txt", object=_object(root, f"{commit}:a.txt"))
        case "a-tree":
            return root, at("dir", object=_object(root, f"{commit}:dir"))
        case "a-submodule-entry":
            module = ReadBaseFileRequest(
                commit=names["with_module"], path="module", object="1" * 40
            )
            return root, module
        case "trailing-space":
            return root, at("trail ")
        case "the-same-name-trimmed":
            return root, at("trail", object=_object(root, f"{commit}:trail "))
        case "leading-space":
            return root, at(" lead")
        case "two-spaces":
            return root, at("two  spaces")
        case "tab-and-colon":
            return root, at("ta\tb:colon.txt")
        case "non-ascii":
            return root, at("ünï.md")
        case "a-subdirectory-session":
            request = ReadBaseFileRequest(
                commit=commit, path="f.txt", object=_object(root, f"{commit}:sub/f.txt")
            )
            return root / "sub", request
    raise AssertionError(case)


@pytest.mark.parametrize("case", _MATRIX)
async def test_the_batch_process_answers_every_read_as_the_spawning_path_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started, case: str
) -> None:
    root = tmp_path / "repo"
    names = _matrix_repository(root)
    folder, request = _matrix_request(root, names, case)

    batch = await _answer(folder, request)
    with monkeypatch.context() as spawning:
        _spawning_only(spawning)
        spawned = await _answer(folder, request)

    assert batch == spawned
    assert started.batch, "the read never asked the batch process"
    # Only `<commit>:<path>` is ever looked up: never an object on its own.
    infos = [line for data in started.written for line in data.split(b"\n") if line]
    assert all(
        line.startswith(f"info {request.commit}:".encode()) or not line.startswith(b"info ")
        for line in infos
    ), infos


async def test_the_matrix_reads_differ_where_they_should(tmp_path: Path, started: Started) -> None:
    """The matrix compares real answers: each refusal is the one the spawning path gives."""
    root = tmp_path / "repo"
    names = _matrix_repository(root)
    answers = {case: await _answer(*_matrix_request(root, names, case)) for case in _MATRIX}

    assert answers["text"][-1] == b"a\n"
    assert answers["binary"][3] != answers["text"][3]  # its encoding
    assert answers["empty"][1:2] == (0,) and answers["empty"][-1] == b""
    assert answers["a-symlink"][-1] == b"a.txt"  # the link's stored target
    assert answers["over-the-limit"][2] is True  # truncated
    assert answers["trailing-space"][-1] == b"'trail '\n"
    assert answers["a-subdirectory-session"][-1] == b"in sub\n"
    precondition = (
        "refused",
        Code.FAILED_PRECONDITION,
        "That path at this commit isn't the blob requested",
    )
    for case in (
        "another-blob-at-the-path",
        "another-blob-and-the-requested-one-absent",
        "missing-path",
        "a-tree",
        "a-submodule-entry",
        "the-same-name-trimmed",
    ):
        assert answers[case] == precondition, case
    assert answers["the-path's-blob-absent-from-the-clone"][:2] == ("refused", Code.NOT_FOUND)


# ── Reuse, caps and timers, against real Git ──────────────────────────────────


def _one_blob_repository(root: Path, text: str = "a\n") -> ReadBaseFileRequest:
    _repository(root)
    if text != "a\n":
        (root / "a.txt").write_text(text)
        _commit_all(root, "text")
    commit = _object(root, "HEAD")
    return ReadBaseFileRequest(commit=commit, path="a.txt", object=_object(root, "HEAD:a.txt"))


async def test_reads_of_one_repository_share_one_process(tmp_path: Path, started: Started) -> None:
    request = _one_blob_repository(tmp_path / "repo")

    for _ in range(20):
        assert (await _answer(tmp_path / "repo", request))[-1] == b"a\n"

    assert len(started.batch) == 1
    # Each request ends in `flush`: with `--buffer`, Git answers nothing before one.
    requests = b"".join(started.written).split(b"\n")
    assert requests.count(b"flush") == 40


async def test_reads_at_once_use_at_most_two_processes_each_with_its_own_content(
    tmp_path: Path, started: Started
) -> None:
    root = tmp_path / "repo"
    _repository(root)
    for index in range(6):
        (root / f"f{index}.txt").write_text(f"file {index}\n")
    commit = _commit_all(root, "six")
    requests = [
        ReadBaseFileRequest(
            commit=commit, path=f"f{index}.txt", object=_object(root, f"{commit}:f{index}.txt")
        )
        for index in range(6)
    ]

    answers = await asyncio.gather(*(_answer(root, request) for request in requests))

    assert [answer[-1] for answer in answers] == [f"file {index}\n".encode() for index in range(6)]
    assert 1 <= len(started.batch) <= blob_reader.PER_REPOSITORY


async def test_the_host_keeps_at_most_eight_closing_the_least_recently_used(
    tmp_path: Path, started: Started
) -> None:
    roots = [tmp_path / f"repo{index}" for index in range(9)]
    requests = [_one_blob_repository(root) for root in roots]

    for root, request in zip(roots, requests, strict=True):
        assert (await _answer(root, request))[-1] == b"a\n"
    # The closed process is reaped in the background.
    await poll_until_async(lambda: started.batch[0].returncode is not None, timeout_s=10)

    assert len(started.batch) == 9
    assert len(started.running()) == blob_reader.PER_HOST  # the first, used longest ago, went


async def test_with_eight_processes_busy_another_read_waits_rather_than_start_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    roots = [tmp_path / f"repo{index}" for index in range(9)]
    requests = [_one_blob_repository(root) for root in roots]
    for root, request in zip(roots[:8], requests[:8], strict=True):
        await _answer(root, request)
    busy = blob_reader._registry().all()
    assert len(busy) == blob_reader.PER_HOST
    for process in busy:
        await process.lock.acquire()
    monkeypatch.setattr(working_copy, "READ_DEADLINE_S", 0.5)
    try:
        answer = await _answer(roots[8], requests[8])
    finally:
        for process in busy:
            process.lock.release()

    assert answer[:2] == ("refused", Code.DEADLINE_EXCEEDED)
    assert len(started.batch) == blob_reader.PER_HOST


async def test_an_idle_process_closes_and_one_past_its_lifetime_retires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    request = _one_blob_repository(tmp_path / "repo")
    monkeypatch.setattr(blob_reader, "IDLE_S", 0.05)
    await _answer(tmp_path / "repo", request)
    await poll_until_async(lambda: started.batch and started.running() == [], timeout_s=10)

    monkeypatch.setattr(blob_reader, "IDLE_S", 30.0)
    monkeypatch.setattr(blob_reader, "LIFETIME_READS", 2)
    for _ in range(3):
        await _answer(tmp_path / "repo", request)
    # Two reads each, then a new one: the second retired after its second read.
    assert len(started.batch) == 3
    assert len(started.running()) == 1

    await blob_reader.close_all()
    now = [1_000.0]
    monkeypatch.setattr(blob_reader, "clock", lambda: now[0])
    monkeypatch.setattr(blob_reader, "LIFETIME_READS", 10_000)
    await _answer(tmp_path / "repo", request)
    now[0] += blob_reader.LIFETIME_S
    await _answer(tmp_path / "repo", request)
    assert len(started.batch) == 5


async def test_a_commit_made_after_the_first_read_is_read_by_the_same_process(
    tmp_path: Path, started: Started
) -> None:
    root = tmp_path / "repo"
    request = _one_blob_repository(root)
    await _answer(root, request)
    later = _one_blob_repository_change(root)

    assert (await _answer(root, later))[-1] == b"later\n"
    assert len(started.batch) == 1


def _one_blob_repository_change(root: Path) -> ReadBaseFileRequest:
    (root / "a.txt").write_text("later\n")
    commit = _commit_all(root, "later")
    return ReadBaseFileRequest(
        commit=commit, path="a.txt", object=_object(root, f"{commit}:a.txt")
    )


async def test_a_repository_made_again_at_its_path_gets_a_new_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    root = tmp_path / "repo"
    old = _one_blob_repository(root, "only in the old clone\n")
    # Packed, so a process that read it keeps the pack mapped after the clone is deleted.
    _git(root, "repack", "-a", "-d", "-q")
    assert (await _answer(root, old))[-1] == b"only in the old clone\n"
    shutil.rmtree(root)
    new = _one_blob_repository(root)

    # The old process still maps the old packs, but it's retired before this read, which
    # answers as the spawning path does in the new clone: that commit isn't in it.
    gone = await _answer(root, old)
    with monkeypatch.context() as spawning:
        _spawning_only(spawning)
        assert gone == await _answer(root, old)
    assert gone[0] == "refused"
    assert (await _answer(root, new))[-1] == b"a\n"
    # The old clone's process is gone, and the new clone's read ran on one started after it.
    await poll_until_async(lambda: started.batch[0].returncode is not None, timeout_s=10)
    assert started.batch[-1].returncode is None and len(started.batch) > 1


def _prune_history(root: Path) -> ReadBaseFileRequest:
    """Replace ``root``'s only branch with unrelated history and prune the old objects."""
    _git(root, "checkout", "-q", "--orphan", "replacement")
    (root / "a.txt").write_text("replacement\n")
    commit = _commit_all(root, "replacement")
    _git(root, "branch", "-D", "main")
    _git(root, "reflog", "expire", "--expire=now", "--all")
    _git(root, "-c", "gc.cruftPacks=false", "gc", "-q", "--prune=now")
    return ReadBaseFileRequest(
        commit=commit, path="a.txt", object=_object(root, f"{commit}:a.txt")
    )


async def _answers_as_spawning(
    folder: Path, request: ReadBaseFileRequest, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, ...]:
    answer = await _answer(folder, request)
    with monkeypatch.context() as spawning:
        _spawning_only(spawning)
        assert answer == await _answer(folder, request)
    return answer


async def test_history_pruned_after_a_read_is_refused_as_the_spawning_path_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    root = tmp_path / "repo"
    old = _one_blob_repository(root, "pruned later\n")
    # Packed, so the process that reads it keeps that pack after gc deletes it.
    _git(root, "repack", "-a", "-d", "-q")
    assert (await _answer(root, old))[-1] == b"pruned later\n"
    replacement = _prune_history(root)

    assert (await _answers_as_spawning(root, old, monkeypatch))[0] == "refused"
    assert (await _answer(root, replacement))[-1] == b"replacement\n"
    # The first process saw the old packs; the reads after the prune ran on a later one.
    await poll_until_async(lambda: started.batch[0].returncode is not None, timeout_s=10)
    assert started.batch[-1].returncode is None and len(started.batch) > 1


async def test_a_process_started_after_the_store_changed_serves_it(
    tmp_path: Path, started: Started
) -> None:
    root = tmp_path / "repo"
    await _answer(root, _one_blob_repository(root))
    await blob_reader.close_all()
    _git(root, "repack", "-a", "-d", "-q")  # a new pack since the last check
    request = _one_blob_repository_change(root)

    assert (await _answer(root, request))[-1] == b"later\n"
    # The store was checked afresh for the process this read started, so it was kept.
    assert len(started.batch) == 2
    assert len(blob_reader._registry().all()) == 1


async def test_history_pruned_while_a_read_is_answered_isnt_believed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    root = tmp_path / "repo"
    old = _one_blob_repository(root, "pruned during the read\n")
    _git(root, "repack", "-a", "-d", "-q")
    real_read = blob_reader._BatchProcess.read

    async def pruned_meanwhile(self: Any, *args: Any) -> blob_reader.BlobRead:
        answered = await real_read(self, *args)
        await asyncio.to_thread(_prune_history, root)
        return answered

    monkeypatch.setattr(blob_reader._BatchProcess, "read", pruned_meanwhile)
    answer = await _answer(root, old)
    monkeypatch.undo()

    # The process answered from a pack deleted before its answer was used: the spawning
    # path read again instead, after the prune.
    assert answer[0] == "refused"
    with monkeypatch.context() as spawning:
        _spawning_only(spawning)
        assert answer == await _answer(root, old)
    await poll_until_async(lambda: started.batch[0].returncode is not None, timeout_s=10)


@pytest.mark.parametrize("change", ["alternates-removed", "alternate-pruned"])
async def test_objects_an_alternate_no_longer_gives_are_refused_as_the_spawning_path_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started, change: str
) -> None:
    origin = tmp_path / "origin"
    old = _one_blob_repository(origin, "only in the alternate\n")
    _git(origin, "repack", "-a", "-d", "-q")
    borrower = tmp_path / "borrower"
    _git(tmp_path, "clone", "-q", "--shared", str(origin), str(borrower))
    assert (await _answer(borrower, old))[-1] == b"only in the alternate\n"

    if change == "alternates-removed":
        (borrower / ".git" / "objects" / "info" / "alternates").unlink()
    else:
        _prune_history(origin)

    assert (await _answers_as_spawning(borrower, old, monkeypatch))[0] == "refused"
    await poll_until_async(lambda: started.batch[0].returncode is not None, timeout_s=10)


async def test_alternates_git_wouldnt_follow_use_the_spawning_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    root = tmp_path / "repo"
    request = _one_blob_repository(root)
    alternates = root / ".git" / "objects" / "info" / "alternates"
    # A quoted name, read as written only if unquoting were skipped; a NUL inside a name; and
    # a file past the size read.
    (alternates.parent.parent / '"quoted"' / "pack").mkdir(parents=True)
    for text in ('"quoted"\n', f"{tmp_path}/a\0name\n", "#" * (64 * 1024 + 1)):
        alternates.write_text(text)
        assert (await _answers_as_spawning(root, request, monkeypatch))[-1] == b"a\n"
        assert not started.batch

    # Six alternates deep, one past the five Git follows.
    chain = [tmp_path / f"alternate{index}" for index in range(6)]
    for directory in chain:
        (directory / "pack").mkdir(parents=True)
    alternates.write_text(f"{chain[0]}\n")
    for directory, following in itertools.pairwise(chain):
        (directory / "info").mkdir()
        (directory / "info" / "alternates").write_text(f"{following}\n")
    assert (await _answer(root, request))[-1] == b"a\n"
    assert not started.batch

    (chain[-2] / "info" / "alternates").unlink()  # five deep: followed
    assert (await _answer(root, request))[-1] == b"a\n"
    assert started.batch


async def test_git_version_is_read_once_and_only_at_the_first_read(
    tmp_path: Path, started: Started
) -> None:
    request = _one_blob_repository(tmp_path / "repo")
    from omnigent.host import workspace_service

    workspace_service.capabilities()
    assert not [argv for argv in started.argvs if "version" in argv]

    await _answer(tmp_path / "repo", request)
    await _answer(tmp_path / "repo", request)

    assert len([argv for argv in started.argvs if argv[-1:] == ["version"]]) == 1


async def test_shutdown_leaves_no_batch_process_running(tmp_path: Path, started: Started) -> None:
    for index in range(3):
        root = tmp_path / f"repo{index}"
        await _answer(root, _one_blob_repository(root))
    pids = [process.pid for process in started.batch]

    from omnigent.host import connect

    await connect._close_blob_readers()

    assert started.running() == []
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


# ── Fallbacks ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("separator", ["\n", "\r"])
async def test_a_path_the_line_protocol_cant_carry_uses_the_spawning_path(
    tmp_path: Path, started: Started, separator: str
) -> None:
    root = tmp_path / "repo"
    _repository(root)
    name = f"odd{separator}name.txt"
    try:
        (root / name).write_text("odd\n")
    except OSError:
        pytest.skip("this filesystem refuses the name")
    commit = _commit_all(root, "odd")
    request = ReadBaseFileRequest(
        commit=commit, path=name, object=_git(root, "rev-parse", f"{commit}:{name}").strip()
    )

    assert (await _answer(root, request))[-1] == b"odd\n"
    assert started.batch == []


async def test_a_snapshot_store_and_an_older_git_use_the_spawning_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    request = _one_blob_repository(tmp_path / "repo")
    repository = await GitRepository.discover(tmp_path / "repo", Deadline(10))
    assert repository is not None
    store = GitRepository(
        working_directory=repository.working_directory,
        git_directory=repository.git_directory,
        common_directory=repository.common_directory,
        top_level=repository.top_level,
        prefix="",
        store_environment={"GIT_INDEX_FILE": str(tmp_path / "index")},
    )
    read = await blob_reader.read_blob(
        store, request.commit, "a.txt", request.object, 1_000, Deadline(10)
    )
    assert read is None and started.batch == []

    async def older(_deadline: Deadline) -> tuple[int, int]:
        return (2, 35)

    monkeypatch.setattr(runner, "git_version", older)
    assert (await _answer(tmp_path / "repo", request))[-1] == b"a\n"
    assert started.batch == []


# ── A stand-in Git: wrong answers, crashes and silence ────────────────────────

_STAND_IN = r"""
import subprocess, sys, time

mode = sys.argv[1]
out = sys.stdout.buffer


def real(*args):
    return subprocess.run(["git", *args], capture_output=True).stdout


if mode == "eof":
    sys.exit(0)
for line in sys.stdin.buffer:
    command = line.rstrip(b"\n").decode()
    if command == "flush":
        out.flush()
        continue
    if mode == "silent":
        continue
    verb, _, name = command.partition(" ")
    if mode == "other-object":
        # A Git answering, consistently, about another object than the one asked for.
        name = "HEAD:other.txt"
        if verb == "contents":
            name = real("rev-parse", name).strip().decode()
    checked = subprocess.run(
        ["git", "cat-file", "--batch-check"], input=(name + "\n").encode(), capture_output=True
    ).stdout
    if verb == "info":
        if mode == "other-info":
            fields = checked.split()
            checked = b"b" * len(fields[0]) + b" " + b" ".join(fields[1:]) + b"\n"
        if mode == "eof-before-info":
            sys.exit(0)
        out.write(checked)
        if mode == "eof-after-info":
            out.flush()
            sys.exit(0)
        continue
    content = real("cat-file", "blob", name)
    oid, kind, size = checked.split()
    if mode == "other-contents-header":
        out.write(b"c" * len(oid) + b" " + kind + b" " + size + b"\n")
    elif mode == "other-contents-size":
        out.write(oid + b" " + kind + b" " + str(int(size) + 1).encode() + b"\n")
    else:
        out.write(checked)
    if mode == "short-contents":
        out.write(content[:-1])
        out.flush()
        sys.exit(0)
    out.write(content)
    out.write(b"X" if mode == "no-final-newline" else b"\n")
"""


@pytest.fixture
def stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Make the batch process a stand-in answering in ``mode``."""
    script = tmp_path / "stand_in.py"
    script.write_text(_STAND_IN)

    def use(mode: str) -> None:
        monkeypatch.setattr(
            blob_reader,
            "_argv",
            lambda _repository: [sys.executable, str(script), mode, _STAND_IN_MARK],
        )

    return use


@pytest.mark.parametrize(
    "mode",
    [
        "other-info",
        "other-contents-header",
        "other-contents-size",
        "short-contents",
        "no-final-newline",
        "eof-after-info",
    ],
)
async def test_a_reply_that_isnt_exactly_the_one_asked_for_kills_the_process_and_falls_back(
    tmp_path: Path, started: Started, stand_in: Callable[[str], None], mode: str
) -> None:
    request = _one_blob_repository(tmp_path / "repo", "the real text\n")
    stand_in(mode)

    answer = await _answer(tmp_path / "repo", request)

    # The spawning path read it instead, so the answer is still the real blob.
    assert answer[-1] == b"the real text\n"
    await poll_until_async(lambda: started.batch and started.running() == [], timeout_s=10)


async def test_a_process_serving_another_object_is_never_believed(
    tmp_path: Path, started: Started, stand_in: Callable[[str], None]
) -> None:
    """Its replies agree with each other, but name an object nobody asked for."""
    root = tmp_path / "repo"
    request = _one_blob_repository(root, "the real text\n")
    (root / "other.txt").write_text("another object's text\n")
    _commit_all(root, "other")
    stand_in("other-object")

    assert (await _answer(root, request))[-1] == b"the real text\n"
    await poll_until_async(lambda: started.batch and started.running() == [], timeout_s=10)


async def test_a_blob_over_the_limit_is_never_read_and_the_limit_is_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started
) -> None:
    root = tmp_path / "repo"
    request = _one_blob_repository(root, "x" * 5_000)
    request.maximum_bytes = 1_000

    assert (await _answer(root, request))[2] is True  # truncated
    assert not [data for data in started.written if data.startswith(b"contents ")]

    # Whatever limit a caller passes, nothing over the read limit is read.
    monkeypatch.setattr(working_copy, "DEFAULT_MAXIMUM_READ_BYTES", 1_000)
    repository = await GitRepository.discover(root, Deadline(10))
    assert repository is not None
    read = await blob_reader.read_blob(
        repository, request.commit, "a.txt", request.object, 10**9, Deadline(10)
    )
    assert read == blob_reader.BlobRead(5_000, None)
    assert not [data for data in started.written if data.startswith(b"contents ")]


async def test_the_stand_in_answers_a_read_when_it_answers_exactly(
    tmp_path: Path, started: Started, stand_in: Callable[[str], None]
) -> None:
    """The stand-in itself is faithful: with nothing wrong, its answer is the one used."""
    request = _one_blob_repository(tmp_path / "repo", "the real text\n")
    stand_in("exact")

    assert (await _answer(tmp_path / "repo", request))[-1] == b"the real text\n"
    assert len(started.running()) == 1


async def test_a_crash_before_any_reply_is_retried_once_then_falls_back(
    tmp_path: Path, started: Started, stand_in: Callable[[str], None]
) -> None:
    request = _one_blob_repository(tmp_path / "repo")
    stand_in("eof-before-info")

    assert (await _answer(tmp_path / "repo", request))[-1] == b"a\n"
    assert len(started.batch) == 2  # the first, then its one retry


async def test_a_process_killed_between_reads_is_replaced(
    tmp_path: Path, started: Started
) -> None:
    request = _one_blob_repository(tmp_path / "repo")
    await _answer(tmp_path / "repo", request)
    os.killpg(started.batch[0].pid, signal.SIGKILL)

    assert (await _answer(tmp_path / "repo", request))[-1] == b"a\n"
    assert started.batch[-1].returncode is None
    assert len(started.batch) == 2


async def test_a_silent_process_times_out_by_the_deadline_and_is_killed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    started: Started,
    stand_in: Callable[[str], None],
) -> None:
    request = _one_blob_repository(tmp_path / "repo")
    stand_in("silent")
    monkeypatch.setattr(working_copy, "READ_DEADLINE_S", 0.5)

    answer = await _answer(tmp_path / "repo", request)

    assert answer[:2] == ("refused", Code.DEADLINE_EXCEEDED)
    await poll_until_async(lambda: started.batch and started.running() == [], timeout_s=10)


async def test_repeated_crashes_send_the_repository_to_the_spawning_path_for_a_while(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    started: Started,
    stand_in: Callable[[str], None],
) -> None:
    request = _one_blob_repository(tmp_path / "repo")
    now = [1_000.0]
    monkeypatch.setattr(blob_reader, "clock", lambda: now[0])
    stand_in("eof-after-info")

    for _ in range(blob_reader.GUARD_CRASHES):
        assert (await _answer(tmp_path / "repo", request))[-1] == b"a\n"
    crashed = len(started.batch)
    assert (await _answer(tmp_path / "repo", request))[-1] == b"a\n"
    assert len(started.batch) == crashed  # no new process while it falls back

    now[0] += blob_reader.GUARD_FALLBACK_S
    stand_in("exact")
    assert (await _answer(tmp_path / "repo", request))[-1] == b"a\n"
    assert len(started.batch) == crashed + 1


async def test_the_crash_guard_keeps_at_most_64_repositories() -> None:
    registry = blob_reader._registry()

    for index in range(70):
        registry.record_crash((Path(f"/repo{index}/.git"), Path(f"/repo{index}/.git")))

    assert len(registry.guards) == blob_reader.GUARD_ENTRIES
    assert (Path("/repo0/.git"), Path("/repo0/.git")) not in registry.guards
