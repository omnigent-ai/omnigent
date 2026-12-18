"""Host-local pull request associations, independent of the current checkout."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Literal

from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from pydantic import BaseModel, Field

from omnigent.process_logging import data_dir

# Asks a link or unlink to answer with the session's associations, not a full panel read.
ASSOCIATION_REPLY = "association"


class PullRequestRef(BaseModel):
    """A PR belongs to its base repository, including for fork PRs."""

    # Registry files written before git providers existed hold only GitHub PRs.
    provider: str = "github"
    host: str
    repository: str
    number: int
    url: str

    @classmethod
    def from_url(cls, value: str) -> PullRequestRef:
        """Normalize a PR URL with the first registered git provider that recognizes it."""
        from omnigent.git_providers import EnvInstances, resolve_pr_url

        parsed = resolve_pr_url(value.strip(), EnvInstances())
        if parsed is None:
            raise ValueError("No registered git provider recognizes this pull request URL")
        return cls(
            provider=parsed.provider,
            host=parsed.host,
            repository=parsed.repository,
            number=parsed.number,
            url=parsed.url,
        )


class SessionPullRequest(PullRequestRef):
    relationship: Literal["created", "worked_on", "attached", "inferred"]
    source: str
    first_seen_at: float
    last_seen_at: float
    title: str | None = None
    title_checked_at: float = 0
    title_lookup_timed_out: bool = False


class _Associations(BaseModel):
    schema_version: Literal[1] = 1
    prs: list[SessionPullRequest] = Field(default_factory=list)


class _Registry(_Associations):
    excluded: list[str] = Field(default_factory=list)
    observations: list[str] = Field(default_factory=list)
    # Associations the server has not acknowledged, by the revision that last changed them.
    # @deprecated server-pr-tracking compat, remove in 0.24.0 (~2026-11-24): ``None`` marks a
    # file written before reporting existed, whose associations all count as unreported.
    unreported: dict[str, int] | None = None
    revision: int = 0
    # When summaries last read server-selected PRs this registry does not hold.
    unlisted_checked_at: dict[str, float] = Field(default_factory=dict)


class _ProviderRegistry(_Associations):
    order: list[str] = Field(default_factory=list)


class SessionPrRegistry:
    """Atomic per-session files shared by the host and its session runners."""

    def __init__(self, session_id: str, *, root: Path | None = None) -> None:
        self.session_id = session_id
        # Conversation IDs are globally allocated; hashing also confines disk paths.
        key = hashlib.sha256(session_id.encode()).hexdigest()
        self.path = (root or data_dir() / "github" / "session-prs") / f"{key}.json"
        self._providers_path = self.path.with_suffix(".providers.json")

    def _read(self) -> _Registry:
        """Read both files under the legacy lock, migrating pre-split registries."""
        try:
            state = _Registry.model_validate_json(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = _Registry()
        try:
            providers = _ProviderRegistry.model_validate_json(
                self._providers_path.read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            providers = _ProviderRegistry()
        needs_migration = any(pr.provider != "github" for pr in state.prs)
        # The companion is written first, so it wins after an interrupted migration.
        excluded = set(state.excluded)
        entries = {pr.url: pr for pr in [*state.prs, *providers.prs] if pr.url not in excluded}
        # Equal timestamps retain insertion order across files and process restarts.
        order = {url: index for index, url in enumerate(providers.order)}
        state.prs = sorted(entries.values(), key=lambda pr: order.get(pr.url, len(order)))
        if state.unreported is None:
            state.unreported = {pr.url: 0 for pr in state.prs}
        if needs_migration:
            self._write(state)
        return state

    def list(self) -> list[SessionPullRequest]:
        """Read a locked snapshot with explicit activity before inferred PRs.

        :raises ValueError: If the registry is corrupt or busy.
        """
        if not self.path.parent.exists():
            return []
        try:
            with FileLock(str(self.path) + ".lock", timeout=1):
                return sorted(
                    self._read().prs,
                    key=lambda pr: (
                        pr.relationship == "inferred",
                        pr.first_seen_at if pr.relationship == "inferred" else -pr.last_seen_at,
                    ),
                )
        except FileLockTimeout as exc:
            raise ValueError("PR tracking is busy; try again.") from exc

    def version(self) -> tuple[tuple[int, int, int] | None, ...]:
        """Identify the files' current contents without locking or reading them.

        Every write replaces a file, so its inode, modification time or size changes.
        """
        versions: list[tuple[int, int, int] | None] = []
        for path in (self.path, self._providers_path):
            try:
                status = path.stat()
            except OSError:
                versions.append(None)
            else:
                versions.append((status.st_ino, status.st_mtime_ns, status.st_size))
        return tuple(versions)

    def _write(self, state: _Registry, *, legacy_first: bool = False) -> None:
        # Old hosts may rewrite this file; keep foreign associations out of it.
        legacy = state.model_copy(
            update={"prs": [pr for pr in state.prs if pr.provider == "github"]}
        )
        if legacy_first:
            self._write_file(self.path, legacy)
        foreign = [pr for pr in state.prs if pr.provider != "github"]
        if foreign or self._providers_path.exists():
            self._write_file(
                self._providers_path,
                _ProviderRegistry(prs=foreign, order=[pr.url for pr in state.prs]),
            )
        if not legacy_first:
            self._write_file(self.path, legacy)

    @staticmethod
    def _write_file(path: Path, state: _Associations) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".session-prs-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(state.model_dump_json() + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def record(
        self,
        references: Sequence[PullRequestRef],
        *,
        relationship: Literal["created", "worked_on", "attached", "inferred"],
        source: str,
        observation_id: str = "",
        timestamp: float | None = None,
    ) -> None:
        """Upsert associations without losing concurrent writes or replaying removals."""
        if not references:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(str(self.path) + ".lock", timeout=1):
            state = self._read()
            if observation_id and observation_id in state.observations:
                return
            now = time.time() if timestamp is None else timestamp
            entries = {pr.url: pr for pr in state.prs}
            recorded: list[str] = []
            for reference in references:
                reference = PullRequestRef.from_url(reference.url)
                if reference.url in state.excluded:
                    if relationship != "attached":
                        continue
                    state.excluded.remove(reference.url)
                previous = entries.get(reference.url)
                entries[reference.url] = SessionPullRequest(
                    **reference.model_dump(),
                    relationship=(
                        previous.relationship
                        if previous and previous.relationship == "created"
                        else relationship
                    ),
                    source=previous.source if previous else source,
                    first_seen_at=min(previous.first_seen_at, now) if previous else now,
                    last_seen_at=max(previous.last_seen_at, now) if previous else now,
                    title=previous.title if previous else None,
                    title_checked_at=previous.title_checked_at if previous else 0,
                    title_lookup_timed_out=previous.title_lookup_timed_out if previous else False,
                )
                recorded.append(reference.url)
            state.prs = list(entries.values())
            if recorded and state.unreported is not None:
                state.revision += 1
                state.unreported.update(dict.fromkeys(recorded, state.revision))
            if observation_id:
                state.observations = [*state.observations[-511:], observation_id]
            self._write(state)

    def update_titles(
        self,
        titles: Mapping[str, str | None],
        *,
        timestamp: float | None = None,
        timed_out_urls: Collection[str] = (),
    ) -> None:
        """Cache title lookups without reordering or recreating removed associations."""
        if not titles:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(str(self.path) + ".lock", timeout=1):
            state = self._read()
            now = time.time() if timestamp is None else timestamp
            changed = False
            for entry in state.prs:
                if entry.url not in titles or entry.title_checked_at > now:
                    continue
                title = titles[entry.url]
                if title is not None:
                    entry.title = title
                entry.title_checked_at = now
                entry.title_lookup_timed_out = title is None and entry.url in timed_out_urls
                changed = True
            listed = {entry.url for entry in state.prs}
            if unlisted := [url for url in titles if url not in listed]:
                # Only the latest summary's unlisted selection is kept, so this stays small.
                state.unlisted_checked_at = {
                    url: max(now, state.unlisted_checked_at.get(url, 0)) for url in unlisted
                }
                changed = True
            if changed:
                self._write(state)

    def unlisted_checked_at(self, url: str) -> float:
        """When a summary last read ``url``, a server-selected PR this registry does not hold.

        :raises ValueError: If the registry is corrupt.
        :raises filelock.Timeout: If the registry is busy.
        """
        if not self.path.parent.exists():
            return 0
        with FileLock(str(self.path) + ".lock", timeout=1):
            return self._read().unlisted_checked_at.get(url, 0)

    def pending_reports(self) -> tuple[int, Sequence[SessionPullRequest]]:
        """Return the registry revision and the associations the server has not acknowledged.

        :raises ValueError: If the registry is corrupt.
        :raises filelock.Timeout: If the registry is busy.
        """
        if not self.path.parent.exists():
            return 0, []
        with FileLock(str(self.path) + ".lock", timeout=1):
            state = self._read()
            unreported = state.unreported or {}
            return state.revision, [pr for pr in state.prs if pr.url in unreported]

    def mark_reported(self, revision: int, urls: Collection[str]) -> None:
        """Forget reports the server acknowledged, keeping changes made after ``revision``.

        :param revision: The revision :meth:`pending_reports` returned with the sent entries.
        :param urls: The URLs that were sent.
        """
        if not self.path.parent.exists():
            return
        with FileLock(str(self.path) + ".lock", timeout=1):
            state = self._read()
            unreported = state.unreported or {}
            kept = {
                url: changed
                for url, changed in unreported.items()
                if url not in urls or changed > revision
            }
            if kept != state.unreported:
                state.unreported = kept
                self._write(state)

    def remove(self, url: str) -> None:
        """Remember removal so subsequent hook replay cannot attach the PR again."""
        reference = PullRequestRef.from_url(url)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(str(self.path) + ".lock", timeout=1):
            state = self._read()
            state.prs = [pr for pr in state.prs if pr.url != reference.url]
            if state.unreported is not None:
                state.unreported.pop(reference.url, None)
            if reference.url not in state.excluded:
                state.excluded.append(reference.url)
            # Commit the exclusion before deleting its companion association.
            self._write(state, legacy_first=reference.provider != "github")


def observation_key(source: str, call_id: str, payload: object) -> str:
    """Prefer stable provider call IDs; hash payloads when a transport omits one."""
    value = call_id or json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(f"{source}:{value}".encode()).hexdigest()
