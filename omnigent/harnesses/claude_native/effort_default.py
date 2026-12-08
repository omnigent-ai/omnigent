"""Keep the user's saved Claude defaults when Omnigent switches one session's effort or model.

Claude Code's ``/effort <level>`` and ``/model <id>`` also save the choice as the user's
default for new sessions, in their ``settings.json``: ``effortLevel`` (top-level and per
model under ``modelSettings``) and ``model``. A live switch from Omnigent should change
only its own session. Each switch therefore records the saved values before it types its
command, and a watcher puts back what Claude rewrote:

- an effort value rewritten to a level a pending effort switch asked for;
- the saved model, on any change while a model switch is pending, since Claude saves an
  alias such as ``sonnet`` rather than the id that was typed.

A value the person changes otherwise is kept, and later restores put that one back
instead. Nothing else in the file is touched.

Switches on one host share one record per settings file, kept under a file lock, so
overlapping switches all restore the values from before the first of them.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Any

from omnigent._platform import stable_user_id

_logger = logging.getLogger(__name__)

EFFORT_KEY = "effortLevel"
MODEL_KEY = "model"
_MODEL_SETTINGS_KEY = "modelSettings"
EFFORT_SWITCH = "effort"
MODEL_SWITCH = "model"
# A switch typed into a busy pane runs when that turn ends, so the watch covers a long turn.
WATCH_SECONDS = 20 * 60.0
_POLL_SECONDS = 0.25
# After a restore, keep watching this long for a further write before stopping.
_QUIET_SECONDS = 3.0
# Re-read even with an unchanged file stamp this often, in case a read caught a half write.
_RECHECK_SECONDS = 2.0
_MISSING = object()

#: Where a saved value sits: ``("model",)``, ``("effortLevel",)`` or
#: ``("modelSettings", model, "effortLevel")``.
EffortKey = tuple[str, ...]
_SAVED_MODEL = (MODEL_KEY,)


def user_settings_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the user settings file Claude saves ``/effort`` to.

    :param env: The environment to resolve from; ``None`` uses this process's.
    :returns: ``$CLAUDE_CONFIG_DIR/settings.json``, else ``~/.claude/settings.json``.
    """
    env = os.environ if env is None else env
    configured = env.get("CLAUDE_CONFIG_DIR")
    if configured:
        return Path(configured).expanduser() / "settings.json"
    home = env.get("HOME")
    return (Path(home) if home else Path.home()) / ".claude" / "settings.json"


def saved_efforts(settings: Mapping[str, Any]) -> dict[EffortKey, Any]:
    """Every effort value *settings* saves, top-level and per model."""
    efforts: dict[EffortKey, Any] = {}
    if EFFORT_KEY in settings:
        efforts[(EFFORT_KEY,)] = settings[EFFORT_KEY]
    models = settings.get(_MODEL_SETTINGS_KEY)
    if isinstance(models, dict):
        for model, entry in models.items():
            if isinstance(entry, dict) and EFFORT_KEY in entry:
                efforts[(_MODEL_SETTINGS_KEY, model, EFFORT_KEY)] = entry[EFFORT_KEY]
    return efforts


def saved_defaults(settings: Mapping[str, Any]) -> dict[EffortKey, Any]:
    """Every saved value a live switch can rewrite: the efforts and the model."""
    values = saved_efforts(settings)
    if MODEL_KEY in settings:
        values[_SAVED_MODEL] = settings[MODEL_KEY]
    return values


def _put_back(settings: dict[str, Any], key: EffortKey, value: Any) -> None:
    """Set *key* to *value* in *settings*, or remove it when *value* is ``_MISSING``."""
    if len(key) == 1:
        if value is _MISSING:
            settings.pop(key[0], None)
        else:
            settings[key[0]] = value
        return
    _, model, _ = key
    models = settings.setdefault(_MODEL_SETTINGS_KEY, {})
    entry = models.setdefault(model, {})
    if value is not _MISSING:
        entry[EFFORT_KEY] = value
        return
    entry.pop(EFFORT_KEY, None)
    # An entry, or a whole modelSettings, left empty was added by the save itself.
    if not entry:
        models.pop(model, None)
    if not models:
        settings.pop(_MODEL_SETTINGS_KEY, None)


def _switch_saved(key: EffortKey, now: Any, levels: Collection[str], model_pending: bool) -> bool:
    """Whether *now* at *key* is what a pending switch's command saved."""
    if key == _SAVED_MODEL:
        return model_pending
    return isinstance(now, str) and now in levels


def restore_defaults(
    settings: dict[str, Any],
    baseline: Mapping[EffortKey, Any],
    levels: Collection[str],
    *,
    model_pending: bool = False,
) -> bool:
    """Put back each saved value a pending switch's command rewrote since *baseline*.

    :param settings: The parsed settings file, edited in place.
    :param baseline: The saved values before the first pending switch of each kind.
    :param levels: The levels pending effort switches asked for, e.g. ``{"high"}``.
    :param model_pending: Whether a model switch is pending.
    :returns: Whether *settings* changed.
    """
    current = saved_defaults(settings)
    changed = False
    for key in sorted(set(current) | set(baseline)):
        now = current.get(key, _MISSING)
        before = baseline.get(key, _MISSING)
        if now == before or not _switch_saved(key, now, levels, model_pending):
            continue
        _put_back(settings, key, before)
        changed = True
    return changed


def adopt_own_changes(
    baseline: dict[EffortKey, Any],
    current: Mapping[EffortKey, Any],
    levels: Collection[str],
    *,
    model_pending: bool = False,
) -> bool:
    """Take into *baseline* each saved value the person changed themselves.

    A value that differs from *baseline* and isn't what a pending switch saved is the
    person's new default.

    :param baseline: The saved values to restore, edited in place.
    :param current: The saved values now, from :func:`saved_defaults`.
    :param levels: The levels pending effort switches asked for, e.g. ``{"high"}``.
    :param model_pending: Whether a model switch is pending.
    :returns: Whether *baseline* changed.
    """
    changed = False
    for key in set(current) | set(baseline):
        now = current.get(key, _MISSING)
        if now == baseline.get(key, _MISSING) or _switch_saved(key, now, levels, model_pending):
            continue
        if now is _MISSING:
            baseline.pop(key, None)
        else:
            baseline[key] = now
        changed = True
    return changed


def _read_settings(path: Path) -> dict[str, Any] | None:
    """The parsed settings file, ``{}`` when it doesn't exist, ``None`` when unusable."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Half-written by Claude, or not JSON at all: try again on the next poll.
        return None
    return parsed if isinstance(parsed, dict) else None


def _write_settings(path: Path, settings: Mapping[str, Any]) -> None:
    """Replace *path* atomically, keeping its mode; a symlink is followed to its target."""
    target = path.resolve() if path.is_symlink() else path
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
    handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
        os.chmod(temp_name, mode)
        os.replace(temp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


def _record_paths(settings_path: Path) -> tuple[Path, Path]:
    """The shared record and its lock for *settings_path*, in this user's private dir."""
    from omnigent.harnesses.claude_native.bridge import _ensure_private_dir

    digest = hashlib.sha256(str(settings_path).encode("utf-8")).hexdigest()[:16]
    parent = Path(tempfile.gettempdir()) / f"omnigent-{stable_user_id()}"
    root = parent / "claude-effort"
    uid = os.getuid() if hasattr(os, "getuid") else None
    # Owner-only and never a symlink, like the bridge tree beside it.
    _ensure_private_dir(parent, uid)
    _ensure_private_dir(root, uid)
    return root / f"{digest}.json", root / f"{digest}.lock"


@contextlib.contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    import fcntl

    with open(lock_path, "a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _load_record(record_path: Path, now: float) -> dict[str, Any]:
    """The shared record with expired switches dropped; empty when none are pending."""
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        record = {}
    if not isinstance(record, dict):
        record = {}
    switches = record.get("switches")
    live = {
        switch_id: entry
        for switch_id, entry in (switches.items() if isinstance(switches, dict) else ())
        if isinstance(entry, dict)
        and isinstance(entry.get("until"), (int, float))
        and entry["until"] > now
        and isinstance(entry.get("level"), str)
    }
    if not live:
        return {"switches": {}}
    return {"baseline": record.get("baseline") or [], "switches": live}


def _baseline_of(record: Mapping[str, Any]) -> dict[EffortKey, Any]:
    return {tuple(key): value for key, value in record.get("baseline", [])}


def _baseline_list(baseline: Mapping[EffortKey, Any]) -> list[list[Any]]:
    return [[list(key), value] for key, value in baseline.items()]


def _pending(record: Mapping[str, Any]) -> tuple[set[str], bool]:
    """The levels pending effort switches asked for, and whether a model switch is pending."""
    entries = record["switches"].values()
    levels = {
        entry["level"] for entry in entries if entry.get("kind", EFFORT_SWITCH) == EFFORT_SWITCH
    }
    return levels, any(entry.get("kind") == MODEL_SWITCH for entry in entries)


class SavedDefaultGuard:
    """One live effort or model switch's hold on the user's saved defaults.

    :param value: What the switch asks for, e.g. ``"high"`` or a model id.
    :param settings_path: The user settings file; ``None`` resolves it with
        :func:`user_settings_path`.
    :param kind: ``"effort"`` or ``"model"``.
    """

    def __init__(
        self, value: str, settings_path: Path | None = None, *, kind: str = EFFORT_SWITCH
    ) -> None:
        if kind not in (EFFORT_SWITCH, MODEL_SWITCH):
            raise ValueError(f"unknown switch kind {kind!r}")
        self.value = value
        self.kind = kind
        self.settings_path = settings_path or user_settings_path()
        self._id = uuid.uuid4().hex
        self._record_path, self._lock_path = _record_paths(self.settings_path)

    def begin(self) -> None:
        """Record the saved values, unless an earlier pending switch of this kind did."""
        with _locked(self._lock_path):
            now = time.time()
            record = _load_record(self._record_path, now)
            levels, model_pending = _pending(record)
            first_of_kind = not (model_pending if self.kind == MODEL_SWITCH else levels)
            if first_of_kind:
                settings = _read_settings(self.settings_path)
                if settings is None:
                    raise ValueError(f"{self.settings_path} isn't a JSON object")
                current = saved_defaults(settings)
                baseline = _baseline_of(record)
                # This kind's values aren't held by any pending switch, so they're the person's.
                for key in set(baseline) | set(current):
                    if (key == _SAVED_MODEL) == (self.kind == MODEL_SWITCH):
                        if key in current:
                            baseline[key] = current[key]
                        else:
                            baseline.pop(key, None)
                record["baseline"] = _baseline_list(baseline)
            record["switches"][self._id] = {
                "kind": self.kind,
                "level": self.value,
                "until": now + WATCH_SECONDS,
            }
            self._record_path.write_text(json.dumps(record), encoding="utf-8")

    def settle(self) -> bool:
        """Put back saved values that a pending switch's save replaced.

        :returns: Whether the settings file was rewritten.
        """
        with _locked(self._lock_path):
            record = _load_record(self._record_path, time.time())
            if self._id not in record["switches"]:
                return False
            settings = _read_settings(self.settings_path)
            if settings is None:
                return False
            levels, model_pending = _pending(record)
            baseline = _baseline_of(record)
            if adopt_own_changes(
                baseline, saved_defaults(settings), levels, model_pending=model_pending
            ):
                record["baseline"] = _baseline_list(baseline)
                self._record_path.write_text(json.dumps(record), encoding="utf-8")
            if not restore_defaults(settings, baseline, levels, model_pending=model_pending):
                return False
            _write_settings(self.settings_path, settings)
            return True

    def end(self) -> None:
        """Release this switch; the record goes once no switch is pending."""
        with _locked(self._lock_path):
            record = _load_record(self._record_path, time.time())
            record["switches"].pop(self._id, None)
            if record["switches"]:
                self._record_path.write_text(json.dumps(record), encoding="utf-8")
            else:
                with contextlib.suppress(FileNotFoundError):
                    self._record_path.unlink()

    def _stamp(self) -> tuple[int, int] | None:
        try:
            stat = self.settings_path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    async def watch(self, *, watch_seconds: float | None = None) -> None:
        """Undo Claude's save of this switch's choice as the default, then release it."""
        deadline = time.monotonic() + (WATCH_SECONDS if watch_seconds is None else watch_seconds)
        restored_at: float | None = None
        seen: tuple[int, int] | None = None
        checked_at = 0.0
        try:
            while time.monotonic() < deadline:
                stamp = await asyncio.to_thread(self._stamp)
                if stamp != seen or time.monotonic() - checked_at >= _RECHECK_SECONDS:
                    seen, checked_at = stamp, time.monotonic()
                    if await asyncio.to_thread(self.settle):
                        restored_at = time.monotonic()
                        seen = await asyncio.to_thread(self._stamp)
                if restored_at is not None and time.monotonic() - restored_at >= _QUIET_SECONDS:
                    return
                await asyncio.sleep(_POLL_SECONDS)
        except (OSError, ValueError):
            _logger.warning("Couldn't keep the saved Claude effort default", exc_info=True)
        finally:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(self.end)
