"""Authenticated one-turn sender context for native Codex submissions."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

CODEX_SENDER_CONTEXT_KEY_ENV_VAR = "HARNESS_CODEX_NATIVE_SENDER_CONTEXT_KEY"
CODEX_SENDER_CONTEXT_PROTOCOL_FILE = "sender_context_protocol.json"
CODEX_SENDER_CONTEXT_QUEUE_FILE = "pending_sender_context.json"
CODEX_SENDER_CONTEXT_DISABLED_FILE = "sender_context_disabled.json"
CODEX_TMUX_TARGET_FILE = "sender_context_tmux.json"
CODEX_EXTERNAL_INPUT_OPTION = "@omnigent_codex_external_input"

_PROTOCOL_VERSION = 1
_MAX_RECORDS = 32
_MAX_BYTES = 64 * 1024
_LOCK_TIMEOUT_SECONDS = 0.25
_RECORD_TTL_SECONDS = 120.0
_KEYS_LOCK = threading.Lock()
_KEYS: dict[str, str] = {}


class SenderContextUnavailable(RuntimeError):
    """The authenticated sender-context transport cannot safely be used."""


def _bridge_key(bridge_dir: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(bridge_dir)))


def sender_context_key_for_runner(bridge_dir: Path) -> str:
    """Return the runner-owned private key for one Codex bridge."""
    key = _bridge_key(bridge_dir)
    with _KEYS_LOCK:
        return _KEYS.setdefault(key, secrets.token_hex(32))


def sender_context_public_key_for_runner(bridge_dir: Path) -> str:
    """Return the pinned public key for one runner-owned Codex bridge key."""
    return sender_context_public_key(sender_context_key_for_runner(bridge_dir))


def _private_key(signing_key: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    seed = hashlib.sha256(f"codex-sender-context:{signing_key}".encode()).digest()
    return Ed25519PrivateKey.from_private_bytes(seed)


def sender_context_public_key(signing_key: str) -> str:
    """Derive the public verification key for one runner-owned signing key."""
    from cryptography.hazmat.primitives import serialization

    raw = (
        _private_key(signing_key)
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    return base64.urlsafe_b64encode(raw).decode()


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"))
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _read_json(path: Path) -> object:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def configure_protocol(bridge_dir: Path, *, supported: bool) -> None:
    """Advertise proven hook support, clearing records from an older launch."""
    protocol = bridge_dir / CODEX_SENDER_CONTEXT_PROTOCOL_FILE
    queue = bridge_dir / CODEX_SENDER_CONTEXT_QUEUE_FILE
    disabled = bridge_dir / CODEX_SENDER_CONTEXT_DISABLED_FILE
    tmux_target = bridge_dir / CODEX_TMUX_TARGET_FILE
    with _queue_lock(bridge_dir):
        queue.unlink(missing_ok=True)
        disabled.unlink(missing_ok=True)
        tmux_target.unlink(missing_ok=True)
        if supported:
            _atomic_json(protocol, {"version": _PROTOCOL_VERSION})
        else:
            protocol.unlink(missing_ok=True)


def _enable_protocol(bridge_dir: Path) -> bool:
    path = bridge_dir / CODEX_SENDER_CONTEXT_PROTOCOL_FILE
    data = _read_json(path)
    return isinstance(data, dict) and data.get("version") == _PROTOCOL_VERSION


def _target_bytes(socket_path: str, tmux_target: str) -> bytes:
    return json.dumps(
        {"socket_path": socket_path, "tmux_target": tmux_target},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def write_tmux_target(
    bridge_dir: Path,
    socket_path: Path,
    tmux_target: str,
    *,
    signing_key: str,
) -> None:
    """Publish the private Codex pane used to detect competing terminal input."""
    socket = str(socket_path)
    signature = _private_key(signing_key).sign(
        b"tmux-target\0" + _target_bytes(socket, tmux_target)
    )
    _atomic_json(
        bridge_dir / CODEX_TMUX_TARGET_FILE,
        {
            "socket_path": socket,
            "tmux_target": tmux_target,
            "signature": base64.urlsafe_b64encode(signature).decode(),
        },
    )


def terminal_input_is_clean(bridge_dir: Path, public_key: str) -> bool:
    """Fail closed unless the pane proves no direct or attached-TTY input occurred."""
    from cryptography.exceptions import InvalidSignature

    data = _read_json(bridge_dir / CODEX_TMUX_TARGET_FILE)
    if not isinstance(data, dict):
        return False
    socket_path = data.get("socket_path")
    target = data.get("tmux_target")
    signature = data.get("signature")
    if (
        not isinstance(socket_path, str)
        or not socket_path
        or not isinstance(target, str)
        or not target
        or not isinstance(signature, str)
        or not signature
    ):
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(public_key)).verify(
            base64.urlsafe_b64decode(signature),
            b"tmux-target\0" + _target_bytes(socket_path, target),
        )
    except (InvalidSignature, ValueError):
        return False
    try:
        result = subprocess.run(
            [
                "tmux",
                "-S",
                socket_path,
                "show-options",
                "-gv",
                "-t",
                target,
                CODEX_EXTERNAL_INPUT_OPTION,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=0.25,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == "0"


def disable_sender_context(bridge_dir: Path) -> None:
    """Poison pending attribution after a managed record cannot be queued."""
    _atomic_json(bridge_dir / CODEX_SENDER_CONTEXT_DISABLED_FILE, {"disabled": True})


def sender_context_sentinel_needed(bridge_dir: Path) -> bool:
    """Whether a gate-off prompt must clear stale or poisoned attribution."""
    return (bridge_dir / CODEX_SENDER_CONTEXT_QUEUE_FILE).exists() or (
        bridge_dir / CODEX_SENDER_CONTEXT_DISABLED_FILE
    ).exists()


def prompt_digest(input_items: Sequence[Mapping[str, object]]) -> str:
    """Hash the exact text representation Codex's prompt hook receives."""
    prompt = "".join(
        text
        for item in input_items
        if item.get("type") == "text" and isinstance((text := item.get("text")), str)
    )
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _record_bytes(record: Mapping[str, str]) -> bytes:
    signed = {
        key: record.get(key, "")
        for key in (
            "id",
            "thread_id",
            "turn_id",
            "mode",
            "prompt",
            "sender",
            "created_at",
        )
    }
    return json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()


def _sign(record: Mapping[str, str], signing_key: str) -> str:
    signature = _private_key(signing_key).sign(b"record\0" + _record_bytes(record))
    return base64.urlsafe_b64encode(signature).decode()


def _verify(record: Mapping[str, str], public_key: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    signature = record.get("signature")
    try:
        raw_key = base64.urlsafe_b64decode(public_key)
        raw_signature = base64.urlsafe_b64decode(signature or "")
        Ed25519PublicKey.from_public_bytes(raw_key).verify(
            raw_signature, b"record\0" + _record_bytes(record)
        )
    except (InvalidSignature, ValueError):
        return False
    return True


@contextlib.contextmanager
def _queue_lock(bridge_dir: Path) -> Iterator[None]:
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - native Codex is POSIX-only.
        raise SenderContextUnavailable("sender-context locking is unavailable") from exc
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        bridge_dir / f"{CODEX_SENDER_CONTEXT_QUEUE_FILE}.lock",
        os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise SenderContextUnavailable("sender-context lock timed out") from exc
                time.sleep(0.01)
        yield
    finally:
        os.close(descriptor)


def _records(bridge_dir: Path) -> list[dict[str, str]]:
    data = _read_json(bridge_dir / CODEX_SENDER_CONTEXT_QUEUE_FILE)
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    required = {
        "id",
        "thread_id",
        "turn_id",
        "mode",
        "prompt",
        "sender",
        "created_at",
        "signature",
    }
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and required.issubset(entry)
        and all(isinstance(entry[key], str) for key in required)
    ]


def _write_records(bridge_dir: Path, entries: list[dict[str, str]]) -> None:
    path = bridge_dir / CODEX_SENDER_CONTEXT_QUEUE_FILE
    if not entries:
        path.unlink(missing_ok=True)
        return
    value = {"entries": entries}
    raw = json.dumps(value, separators=(",", ":")).encode()
    if len(raw) > _MAX_BYTES:
        raise SenderContextUnavailable("sender-context queue reached 64 KiB")
    _atomic_json(path, value)


def add_record(
    bridge_dir: Path,
    *,
    thread_id: str,
    turn_id: str | None,
    input_items: Sequence[Mapping[str, object]],
    sender: str,
    signing_key: str,
) -> str:
    """Queue one authenticated start/steer record, including an empty-sender sentinel."""
    public_key = sender_context_public_key(signing_key)
    if not _enable_protocol(bridge_dir) or not terminal_input_is_clean(bridge_dir, public_key):
        raise SenderContextUnavailable("sender-context proof is unavailable")
    record = {
        "id": secrets.token_hex(16),
        "thread_id": thread_id,
        "turn_id": turn_id or "",
        "mode": "steer" if turn_id else "start",
        "prompt": prompt_digest(input_items),
        "sender": sender,
        "created_at": str(time.time()),
    }
    record["signature"] = _sign(record, signing_key)
    with _queue_lock(bridge_dir):
        disabled_path = bridge_dir / CODEX_SENDER_CONTEXT_DISABLED_FILE
        entries = (
            []
            if disabled_path.exists()
            else [entry for entry in _records(bridge_dir) if _record_is_fresh(entry)]
        )
        if len(entries) >= _MAX_RECORDS:
            raise SenderContextUnavailable("sender-context queue reached 32 records")
        _write_records(bridge_dir, [*entries, record])
        disabled_path.unlink(missing_ok=True)
    return record["id"]


def remove_record(bridge_dir: Path, record_id: str) -> None:
    """Remove a failed request's record or report that fail-closed cleanup failed."""
    with _queue_lock(bridge_dir):
        entries = _records(bridge_dir)
        _write_records(bridge_dir, [entry for entry in entries if entry["id"] != record_id])


def _record_is_fresh(record: Mapping[str, str]) -> bool:
    try:
        return time.time() - float(record["created_at"]) <= _RECORD_TTL_SECONDS
    except (KeyError, ValueError):
        return False


def take_context(
    bridge_dir: Path,
    payload: Mapping[str, object],
    *,
    public_key: str,
) -> str | None:
    """Consume the unique signed record matching this trusted Codex hook invocation."""
    protocol = _read_json(bridge_dir / CODEX_SENDER_CONTEXT_PROTOCOL_FILE)
    if not isinstance(protocol, dict) or protocol.get("version") != _PROTOCOL_VERSION:
        return None
    prompt = payload.get("prompt")
    thread_id = payload.get("session_id")
    turn_id = payload.get("turn_id")
    if not all(isinstance(value, str) and value for value in (public_key, thread_id, turn_id)):
        return None
    disabled_path = bridge_dir / CODEX_SENDER_CONTEXT_DISABLED_FILE
    if disabled_path.exists():
        return None
    digest = hashlib.sha256((prompt if isinstance(prompt, str) else "").encode()).hexdigest()
    matches: list[dict[str, str]] = []
    try:
        with _queue_lock(bridge_dir):
            if disabled_path.exists():
                return None
            entries = [entry for entry in _records(bridge_dir) if _record_is_fresh(entry)]
            matches = [
                entry
                for entry in entries
                if entry["thread_id"] == thread_id
                and entry["prompt"] == digest
                and (entry["turn_id"] == turn_id or not entry["turn_id"])
                and _verify(entry, public_key)
            ]
            consumed = {entry["id"] for entry in matches}
            if consumed:
                _write_records(
                    bridge_dir, [entry for entry in entries if entry["id"] not in consumed]
                )
    except (OSError, SenderContextUnavailable):
        return None
    if (
        len(matches) != 1
        or disabled_path.exists()
        or not terminal_input_is_clean(bridge_dir, public_key)
    ):
        return None
    match = matches[0]
    if match["mode"] == "steer" and match["turn_id"] != turn_id:
        return None
    return match["sender"]
