"""Restore saved Claude defaults after a live effort or model switch.

Overlapping switches share a private, locked record. Effort writes matching a
pending selection are restored; other effort edits become the new baseline.
Model writes must match a pending selection, including its known aliases.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import stat
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from omnigent.harnesses.claude_native.bridge import _atomic_write_user_json, _ensure_private_dir
from omnigent.models.claude_model_vocabulary import matches_claude_model
from omnigent.onboarding.ambient import claude_user_settings_path
from omnigent.process_logging import data_dir

_logger = logging.getLogger(__name__)
EFFORT_KEY = "effortLevel"
MODEL_KEY = "model"
_MODEL_PREFIX = "modelSettings."
EFFORT_SWITCH = "effort"
MODEL_SWITCH = "model"
# A busy pane may apply its queued switch only after a long turn.
WATCH_SECONDS = 20 * 60.0
_POLL_SECONDS = 1.0
_LOCK_TIMEOUT_SECONDS = 2.0
_QUIET_SECONDS = 3.0
_MAX_CONSECUTIVE_FAILURES = 30
_MISSING = object()


def saved_defaults(settings: dict[str, Any]) -> dict[str, str]:
    """Flatten saved model and effort values, including per-model efforts."""
    values = {key: settings[key] for key in (EFFORT_KEY, MODEL_KEY) if key in settings}
    models = settings.get("modelSettings")
    if isinstance(models, dict):
        for model, entry in models.items():
            if isinstance(entry, dict) and EFFORT_KEY in entry:
                values[_MODEL_PREFIX + model] = entry[EFFORT_KEY]
    return {key: value for key, value in values.items() if isinstance(value, str)}


def _put_back(settings: dict[str, Any], key: str, value: Any) -> None:
    if key.startswith(_MODEL_PREFIX):
        model = key.removeprefix(_MODEL_PREFIX)
        models = settings["modelSettings"]
        entry = models[model]
        if value is _MISSING:
            entry.pop(EFFORT_KEY, None)
            if not entry:
                models.pop(model, None)
            if not models:
                settings.pop("modelSettings", None)
        else:
            entry[EFFORT_KEY] = value
    elif value is _MISSING:
        settings.pop(key, None)
    else:
        settings[key] = value


def _read_settings(path: Path, *, missing_ok: bool = True) -> dict[str, Any] | None:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except FileNotFoundError:
        return {} if missing_ok else None
    except (OSError, ValueError):
        return None


def _record_paths(settings_path: Path) -> tuple[Path, Path]:
    root = data_dir() / "claude-defaults"
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _ensure_private_dir(root, os.getuid() if hasattr(os, "getuid") else None)
    digest = hashlib.sha256(str(settings_path.resolve()).encode()).hexdigest()[:16]
    return root / f"{digest}.json", root / f"{digest}.lock"


@lru_cache(maxsize=128)
def _warn_malformed_record(path: Path) -> None:
    _logger.warning("Ignoring malformed Claude default guard record: %s", path)


def _load_record(path: Path, now: float) -> dict[str, Any]:
    """Read only an owner-only regular file; discard invalid or expired state."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600
                or (hasattr(os, "getuid") and info.st_uid != os.getuid())
            ):
                raise PermissionError(f"Refusing unsafe Claude default guard record: {path}")
            record = json.load(stream)
        if not (
            isinstance(record, dict)
            and isinstance(baseline := record.get("baseline"), dict)
            and all(
                (key in (EFFORT_KEY, MODEL_KEY) or key.startswith(_MODEL_PREFIX))
                and isinstance(value, str)
                for key, value in baseline.items()
            )
            and isinstance(switches := record.get("switches"), dict)
            and all(
                isinstance(entry, dict)
                and entry.get("kind") in (EFFORT_SWITCH, MODEL_SWITCH)
                and isinstance(entry.get("level"), str)
                and all(
                    isinstance(entry.get(key, []), list)
                    and all(isinstance(value, str) for value in entry.get(key, []))
                    for key in ("expected", "unmarked")
                )
                and isinstance(entry.get("bound", False), bool)
                and type(entry.get("until")) in (int, float)
                and math.isfinite(entry["until"])
                for entry in switches.values()
            )
        ):
            raise ValueError("invalid guard record")
        record["switches"] = {
            key: entry for key, entry in switches.items() if entry["until"] > now
        }
        if record["switches"]:
            return record
    except FileNotFoundError:
        pass
    except (ValueError, OverflowError):
        _warn_malformed_record(path)
    return {"baseline": {}, "switches": {}}


def _pending(record: dict[str, Any]) -> tuple[set[str], bool]:
    entries = record["switches"].values()
    return (
        {entry["level"] for entry in entries if entry["kind"] == EFFORT_SWITCH},
        any(entry["kind"] == MODEL_SWITCH for entry in entries),
    )


def _matches_model(value: str, entry: dict[str, Any]) -> bool:
    return entry["kind"] == MODEL_SWITCH and matches_claude_model(
        value,
        entry.get("expected", [entry["level"]]),
        entry.get("unmarked", []),
        bound_model=entry.get("bound", False),
    )


class SavedDefaultGuard:
    """One switch's hold on saved defaults, including any watch it replaces."""

    def __init__(
        self,
        value: str,
        settings_path: Path | None = None,
        *,
        kind: str = EFFORT_SWITCH,
        expected_models: set[str] | None = None,
        unmarked_models: set[str] | None = None,
        bound_model: bool = False,
    ) -> None:
        if kind not in (EFFORT_SWITCH, MODEL_SWITCH):
            raise ValueError(f"unknown switch kind {kind!r}")
        self.value, self.kind = value, kind
        self._model_spellings = {
            "expected": sorted(expected_models if expected_models is not None else {value}),
            "unmarked": sorted(unmarked_models or ()),
            "bound": bound_model,
        }
        self.settings_path = settings_path or claude_user_settings_path()
        self._id = uuid.uuid4().hex
        self._switch_ids = {self._id}
        self._pending_ids = {self._id}
        self._record_path, self._lock_path = _record_paths(self.settings_path)
        self._active = True

    def take_over(self, previous: SavedDefaultGuard) -> None:
        """Transfer pending-switch cleanup from a watch being replaced."""
        self._switch_ids.update(previous._switch_ids)
        self._pending_ids.update(previous._pending_ids)
        previous._switch_ids.clear()

    def begin(self) -> None:
        """Snapshot unclaimed defaults before registering this switch."""
        with FileLock(self._lock_path, mode=0o600, timeout=_LOCK_TIMEOUT_SECONDS):
            now = time.time()
            record = _load_record(self._record_path, now)
            levels, model_pending = _pending(record)
            if not (model_pending if self.kind == MODEL_SWITCH else levels):
                settings = _read_settings(self.settings_path)
                if settings is None:
                    raise ValueError(f"{self.settings_path} isn't a JSON object")
                current, baseline = saved_defaults(settings), record["baseline"]
                for key in baseline.keys() | current.keys():
                    if (key == MODEL_KEY) == (self.kind == MODEL_SWITCH):
                        if key in current:
                            baseline[key] = current[key]
                        else:
                            baseline.pop(key, None)
            record["switches"][self._id] = {
                "kind": self.kind,
                "level": self.value,
                "until": now + WATCH_SECONDS,
                **(self._model_spellings if self.kind == MODEL_SWITCH else {}),
            }
            _atomic_write_user_json(self._record_path, record)

    def settle(self) -> bool:
        """Restore switch-written defaults and adopt other edits; report settings changes."""
        with FileLock(self._lock_path, mode=0o600, timeout=_LOCK_TIMEOUT_SECONDS):
            record = _load_record(self._record_path, time.time())
            self._pending_ids.intersection_update(record["switches"])
            if not self._switch_ids.intersection(record["switches"]):
                self._active = False
                return False
            settings = _read_settings(self.settings_path, missing_ok=False)
            if settings is None:
                return False
            levels, _ = _pending(record)
            current, baseline = saved_defaults(settings), record["baseline"].copy()
            changed = False
            restored_values: set[str] = set()
            restored_model: str | None = None
            for key in current.keys() | baseline.keys():
                now, before = current.get(key, _MISSING), baseline.get(key, _MISSING)
                if now == before:
                    continue
                switch_saved = isinstance(now, str) and (
                    any(_matches_model(now, entry) for entry in record["switches"].values())
                    if key == MODEL_KEY
                    else now in levels
                )
                if switch_saved:
                    _put_back(settings, key, before)
                    changed = True
                    if key == MODEL_KEY:
                        restored_model = now
                    elif isinstance(now, str):
                        restored_values.add(now)
                elif now is _MISSING:
                    baseline.pop(key, None)
                else:
                    baseline[key] = now
            if baseline != record["baseline"]:
                record["baseline"] = baseline
                _atomic_write_user_json(self._record_path, record)
            if changed:
                mode = stat.S_IMODE(self.settings_path.stat().st_mode)
                _atomic_write_user_json(self.settings_path.resolve(), settings, mode=mode)
                # Repeated writes cannot disambiguate identical picks or model aliases.
                entries = list(record["switches"].values())
                for switch_id in self._pending_ids.copy():
                    entry = record["switches"][switch_id]
                    model = entry["kind"] == MODEL_SWITCH
                    candidates = [
                        other
                        for other in entries
                        if other["kind"] == entry["kind"]
                        and (
                            _matches_model(restored_model, other)
                            if model and restored_model
                            else other["level"] == entry["level"]
                        )
                    ]
                    if len(candidates) == 1 and (
                        bool(restored_model and _matches_model(restored_model, entry))
                        if model
                        else entry["level"] in restored_values
                    ):
                        self._pending_ids.discard(switch_id)
            return changed

    def end(self, *, only_self: bool = False) -> bool:
        """Release selected switches; report whether this watch still owns pending work."""
        switch_ids = {self._id} if only_self else self._switch_ids.copy()
        if not switch_ids:
            return False
        with FileLock(self._lock_path, mode=0o600, timeout=_LOCK_TIMEOUT_SECONDS):
            record = _load_record(self._record_path, time.time())
            for switch_id in switch_ids:
                record["switches"].pop(switch_id, None)
            if record["switches"]:
                _atomic_write_user_json(self._record_path, record)
            else:
                self._record_path.unlink(missing_ok=True)
            self._switch_ids.difference_update(switch_ids)
            self._pending_ids.difference_update(switch_ids)
            return bool(self._switch_ids.intersection(record["switches"]))

    async def watch(self, *, watch_seconds: float | None = None) -> None:
        """Poll at most twenty minutes; quiet exit requires every owned switch to finish."""
        deadline = time.monotonic() + (WATCH_SECONDS if watch_seconds is None else watch_seconds)
        restored_at: float | None = None
        lock_warned = False
        failures = 0
        error_logged = False
        try:
            while self._active and time.monotonic() < deadline:
                try:
                    if await asyncio.to_thread(self.settle):
                        restored_at = time.monotonic()
                    failures = 0
                    error_logged = False
                except FileLockTimeout:
                    failures = 0
                    log = _logger.debug if lock_warned else _logger.warning
                    log("Claude default settings lock is busy; retrying next tick")
                    lock_warned = True
                except Exception:
                    failures += 1
                    if not error_logged:
                        _logger.warning(
                            "Couldn't check the saved Claude default; retrying", exc_info=True
                        )
                        error_logged = True
                    if failures >= _MAX_CONSECUTIVE_FAILURES:
                        _logger.warning(
                            "Stopping Claude default watch after %d consecutive failures; "
                            "the person's default wasn't restored",
                            failures,
                        )
                        return
                if (
                    not self._pending_ids
                    and restored_at is not None
                    and time.monotonic() - restored_at >= _QUIET_SECONDS
                ):
                    return
                if self._active:
                    await asyncio.sleep(_POLL_SECONDS)
        except (OSError, ValueError):
            _logger.warning("Couldn't keep the saved Claude default", exc_info=True)
        finally:
            try:
                await asyncio.to_thread(self.end)
            except Exception:
                _logger.warning(
                    "Couldn't release the saved Claude default guard", exc_info=not error_logged
                )
