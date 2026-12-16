"""Which entries of a directory listing Git ignores, through the hardened runner.

ListDirectory marks them with ``Entry.ignored``, or leaves them out when asked to.
Git decides with its own rules: ``.gitignore`` files at every level,
``.git/info/exclude`` and the global excludes file. Tracked files are never ignored,
and neither is a folder that holds one.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from omnigent.host.workspace_git.runner import (
    LISTING_OUTPUT_BYTES,
    Deadline,
    GitRepository,
    failure,
)

# "./" keeps a leading ":" from reading as pathspec magic; names are otherwise raw, so
# ignore rules see them as they are. ls-files, with literal pathspecs, finds tracked ones.
_PREFIX = "./"


@dataclass(frozen=True)
class DirectoryIgnores:
    """Asks Git which entries of one listed directory it ignores.

    :param repository: The repository holding the directory, found from the directory
        itself, so a submodule or a folder behind a symlink answers for its own files.
    """

    repository: GitRepository

    @classmethod
    async def for_directory(cls, directory: Path, deadline: Deadline) -> DirectoryIgnores | None:
        """The directory's repository, or ``None`` outside one, where nothing is ignored."""
        repository = await GitRepository.discover(directory, deadline)
        return None if repository is None else cls(repository)

    async def ignored(self, names: Sequence[str], deadline: Deadline) -> set[str]:
        """The ``names`` Git ignores: entries of the directory, or paths below it.

        :raises GitError: When Git can't answer.
        """
        if not names:
            return set()
        matched = await self._matching_ignore_rules(names, deadline)
        if not matched:
            return set()
        return matched - await self._holding_tracked_files(matched, deadline)

    async def _matching_ignore_rules(self, names: Sequence[str], deadline: Deadline) -> set[str]:
        stdin = b"".join(os.fsencode(_PREFIX + name) + b"\0" for name in names)
        output = await self.repository.run_unchecked(
            ["check-ignore", "--no-index", "-z", "--stdin"],
            deadline=deadline,
            stdin=stdin,
            stdout_bytes=LISTING_OUTPUT_BYTES,
        )
        # Exit 1 means none of the names is ignored.
        if output.returncode == 1:
            return set()
        if not output.success:
            raise failure(output, "check-ignore")
        asked = set(names)
        records = (os.fsdecode(record) for record in output.stdout.split(b"\0") if record)
        return {name for record in records if (name := record.removeprefix(_PREFIX)) in asked}

    async def _holding_tracked_files(self, names: set[str], deadline: Deadline) -> set[str]:
        """The ``names`` that are tracked files, or folders holding a tracked file.

        Everything below an ignored name is ignored too, so the tracked files under the
        names are the overlap. Asking Git to match them against the rules instead reads every
        folder's rules for every tracked file, which outruns the deadline in a large checkout.
        """
        held: set[str] = set()
        rest = bytearray()
        maximum_depth = max((name.count("/") + 1 for name in names), default=0)

        def consume(chunk: bytes) -> None:
            if held == names:
                return
            end = chunk.rfind(b"\0") + 1
            if not end:
                rest.extend(chunk)
                return
            records = bytes(rest) + chunk[:end] if rest else chunk[:end]
            rest[:] = chunk[end:]
            for record in records.split(b"\0"):
                if record:
                    held.update(
                        names.intersection(_path_and_folders(os.fsdecode(record), maximum_depth))
                    )
                    if held == names:
                        rest.clear()
                        return

        # Keep only requested names, not every tracked descendant and its ancestors.
        output = await self.repository.run_unchecked(
            ["ls-files", "-z", "--cached", "--", *names],
            deadline=deadline,
            stdout_bytes=LISTING_OUTPUT_BYTES,
            stdout_sink=consume,
        )
        if not output.success:
            raise failure(output, "ls-files")
        return held


def _path_and_folders(path: str, maximum_depth: int) -> list[str]:
    """``"a/b/c"`` and its ancestors, no deeper than any requested name."""
    parts = path.split("/", maximum_depth)
    return ["/".join(parts[: depth + 1]) for depth in range(min(maximum_depth, len(parts)))]
