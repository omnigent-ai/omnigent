"""
Shared helpers for materializing multimodal attachment blocks to disk.

Both native executors (Claude Code, Codex) receive user messages whose
image/file content blocks carry resolved base64 data URIs. Inlining that
base64 into the text sent to the native CLI is wrong: Claude Code cannot
view it, and the Codex app-server rejects any turn whose input text
exceeds 1 MiB (``input_too_large``). Instead each executor decodes the
data URI to a file on disk and references it by path — Claude Code attaches
a pasted image path and reads other files with its Read tool, Codex uses a
``localImage`` input item. This module owns that shared decode-and-write step.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import errno
import hashlib
import logging
import mimetypes
import os
import re
import shutil
import stat
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, Literal

import httpx

from omnigent.debug_logging import debug_event
from omnigent.native.image_content import IMAGE_REFERENCE_HEADER, image_file_id
from omnigent.process_logging import data_dir

_logger = logging.getLogger(__name__)
# Image types Claude Code attaches from a pasted path. Others stay file references.
_CLAUDE_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_ATTACHMENT_READ_ATTEMPTS = 3
_ATTACHMENT_RESOLVE_TIMEOUT_S = 60.0
_ATTACHMENT_RETRY_STATUSES = frozenset({408, 500, 502, 503, 504})
# Upload refusals of the image itself: over the image budget after compression
# (413), or a type the session file store won't keep (415).
_REFUSED_IMAGE_STATUSES = frozenset({413, 415})

# Characters that would corrupt a "[Attached: ...]" / "[Attachment ...]"
# marker line for the consumers that regex-match it (forwarders, title
# seeding): brackets end the match early, newlines break the line shape.
_MARKER_UNSAFE = re.compile(r"[\[\]\r\n]")
# Marker-breaking and control characters, kept out of filenames and reference lines.
_FILENAME_UNSAFE = re.compile(r"[\[\]\x00-\x1f\x7f\ud800-\udfff]")
_MAX_FILENAME_BYTES = 200
_MAX_FILENAME_SUFFIX_CHARS = 16
FRAMEWORK_NOTICE_BLOCK_TYPE = "_omnigent_framework_notice"

# Maps a data-URI MIME type to the file extension used when no filename
# is supplied, e.g. ``"image/png"`` -> ``".png"``.
MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
}


@dataclass(frozen=True)
class DataUri:
    """
    Decoded components of a ``data:`` URI.

    :param mime_type: The MIME type, e.g. ``"image/png"``.
    :param base64_payload: The base64-encoded payload following the
        comma, e.g. ``"iVBORw0KGgo..."``.
    """

    mime_type: str
    base64_payload: str


def parse_data_uri(uri: str) -> DataUri:
    """
    Split a ``data:`` URI into its MIME type and base64 payload.

    :param uri: Data URI string,
        e.g. ``"data:image/png;base64,iVBOR..."``.
    :returns: A :class:`DataUri` with the MIME type and base64 payload.
    :raises ValueError: If the URI has no comma separating header from
        payload.
    """
    # "data:image/png;base64,iVBOR..."
    header, _, payload = uri.partition(",")
    if not payload:
        raise ValueError(f"Malformed data URI: no comma separator in {uri[:80]}")
    # header = "data:image/png;base64"
    mime_part = header.removeprefix("data:").removesuffix(";base64")
    return DataUri(mime_type=mime_part, base64_payload=payload)


def decode_data_uri(uri: str) -> tuple[bytes, str] | None:
    """
    Decode a ``data:`` URI's payload, as materializing an attachment does.

    :param uri: Data URI string, e.g. ``"data:image/png;base64,iVBOR..."``.
    :returns: ``(raw_bytes, mime_type)``, or ``None`` when the URI has no
        payload or the payload is not valid base64.
    """
    try:
        parsed = parse_data_uri(uri)
        return base64.b64decode(parsed.base64_payload), parsed.mime_type
    except (ValueError, binascii.Error):
        return None


def claude_image_data(block: Mapping[str, object]) -> DataUri | None:
    """Return the data URI of an image Claude Code attaches natively, or ``None``."""
    image_url = block.get("image_url")
    if (
        block.get("type") != "input_image"
        or not isinstance(image_url, str)
        or not image_url.startswith("data:")
    ):
        return None
    try:
        image = parse_data_uri(image_url)
    except ValueError:
        return None
    return image if image.mime_type in _CLAUDE_IMAGE_MEDIA_TYPES else None


def _file_resource_response(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    try:
        resource = response.json()
    except ValueError as exc:
        raise httpx.HTTPError("The image upload returned invalid file metadata.") from exc
    file_id = resource.get("id") if isinstance(resource, dict) else None
    if not isinstance(file_id, str) or not file_id:
        raise httpx.HTTPError("The image upload returned no file ID.")
    return resource


async def reference_inline_images(
    client: httpx.AsyncClient, *, session_id: str, content: Sequence[object]
) -> list[object]:
    """
    Keep image bytes out of conversation events and reuse session uploads across retries.

    An image the upload refuses is left out, so the rest of the message still reaches the chat.
    """
    files_path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/resources/files"
    referenced: list[object] = []
    for block in content:
        image_url = block.get("image_url") if isinstance(block, dict) else None
        if (
            not isinstance(block, dict)
            or block.get("type") != "input_image"
            or not isinstance(image_url, str)
            or not image_url.startswith("data:image/")
        ):
            referenced.append(block)
            continue
        try:
            parsed = parse_data_uri(image_url)
            image = base64.b64decode(parsed.base64_payload, validate=True)
        except ValueError:
            referenced.append(block)
            continue
        filename = block.get("filename")
        if not isinstance(filename, str) or not filename:
            filename = f"image{_extension_for_mime(parsed.mime_type)}"
        file_id = image_file_id(session_id, image)
        reference_path = f"{files_path}/{file_id}/reference"
        response = await client.post(reference_path, json={}, timeout=10.0)
        if response.status_code in (404, 405):
            uploaded = await client.post(
                files_path,
                files={"file": (filename, image, parsed.mime_type)},
                headers={IMAGE_REFERENCE_HEADER: "1"},
                timeout=60.0,
            )
            if uploaded.status_code in _REFUSED_IMAGE_STATUSES:
                _logger.warning(
                    "Mirroring a user message without an image the server refused: "
                    "session=%s status=%d bytes=%d",
                    session_id,
                    uploaded.status_code,
                    len(image),
                )
                continue
            uploaded_resource = _file_resource_response(uploaded)
            uploaded_id = urllib.parse.quote(uploaded_resource["id"], safe="")
            response = await client.post(
                f"{files_path}/{uploaded_id}/reference", json={}, timeout=10.0
            )
            resource = (
                uploaded_resource
                if response.status_code in (404, 405)
                else _file_resource_response(response)
            )
        else:
            resource = _file_resource_response(response)
        stored_id = resource["id"]
        stored_name = resource.get("name")
        referenced.append(
            {
                "type": "input_image",
                "file_id": stored_id,
                "filename": stored_name
                if isinstance(stored_name, str) and stored_name
                else filename,
            }
        )
    return referenced


# Upload limits for files that the harness opens with filesystem tools.
# The server enforces these per session, including copies between sessions.
MAX_FILESYSTEM_ATTACHMENT_UPLOAD_BYTES: int = 50 * 1024 * 1024
MAX_SESSION_FILESYSTEM_ATTACHMENTS: int = 20
MAX_SESSION_FILESYSTEM_ATTACHMENT_BYTES: int = 200 * 1024 * 1024

# Older runtimes recognize only these extensions without a delivery record.
_LEGACY_FILESYSTEM_ATTACHMENT_EXTENSIONS: frozenset[str] = frozenset(
    {".zip", ".docx", ".xlsx", ".pptx", ".db", ".sqlite", ".sqlite3"}
)
# Match by extension because browsers can mislabel binary files.
DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS: frozenset[str] = (
    _LEGACY_FILESYSTEM_ATTACHMENT_EXTENSIONS | {".mp4", ".mov", ".webm"}
)

# Harnesses supporting uploads and history restoration for these file formats.
FILESYSTEM_ATTACHMENT_HARNESSES: frozenset[str] = frozenset({"claude-native", "codex-native"})

# These adapters already render uploaded attachments as local file paths.
FILESYSTEM_ATTACHMENT_UPLOAD_HARNESSES: frozenset[str] = FILESYSTEM_ATTACHMENT_HARNESSES | {
    "pi-native",
    "cursor-native",
    "kiro-native",
    "goose-native",
    "antigravity-native",
    "qwen-native",
    "kimi-native",
    "hermes-native",
    "devin-native",
}

# Advertised by builds that can deliver and restore these attachments.
CAP_FILESYSTEM_ATTACHMENTS = "filesystem_attachments"

# Advertised by builds that follow the delivery recorded for an upload, so a
# type outside the legacy extensions also reaches the harness as a file.
CAP_FILESYSTEM_ATTACHMENT_DELIVERY = "filesystem_attachment_delivery"

# Key recording how an upload is delivered, in its ``source_metadata`` and on
# the content block a runner rebuilds from it.
DELIVERY_KEY = "delivery"
FILESYSTEM_DELIVERY = "filesystem"
INLINE_DELIVERY = "inline"


@dataclass(frozen=True)
class FilesystemAttachmentPolicy:
    """
    Which uploads a deployment delivers through the harness's filesystem tools.

    :param extensions: Lowercase extensions always delivered as files,
        matched by name before the MIME type, e.g. ``frozenset({".zip"})``.
    :param all_types: Whether every other file that can't be inlined is
        delivered as a file too, instead of being refused.
    """

    extensions: frozenset[str] = DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS
    all_types: bool = False

    def matches(self, filename: str | None) -> bool:
        """Whether *filename* has one of :attr:`extensions`."""
        return bool(filename and PurePath(filename).suffix.lower() in self.extensions)


DEFAULT_FILESYSTEM_ATTACHMENT_POLICY = FilesystemAttachmentPolicy()


def requires_filesystem(filename: str | None) -> bool:
    """
    Whether an attachment needs a harness that can open local files.

    :param filename: The original filename, e.g. ``"report.docx"``.
    :returns: True for supported archives, Office documents, databases, and
        MP4, MOV, and WebM videos.
    """
    return DEFAULT_FILESYSTEM_ATTACHMENT_POLICY.matches(filename)


def uses_filesystem_delivery(filename: str | None, metadata: object) -> bool:
    """
    Whether a stored upload is delivered as a file.

    The upload route records its decision, so a later policy change does not
    alter files a session already holds. Records without one predate it and
    follow the default extensions.

    :param filename: The stored filename, e.g. ``"trace.gz"``.
    :param metadata: The file's ``source_metadata``, or a content block
        rebuilt from it, e.g. ``{"delivery": "filesystem"}``.
    :returns: True when the harness must open the file from disk.
    """
    delivery = metadata.get(DELIVERY_KEY) if isinstance(metadata, Mapping) else None
    if delivery in (FILESYSTEM_DELIVERY, INLINE_DELIVERY):
        return delivery == FILESYSTEM_DELIVERY
    return requires_filesystem(filename)


def filesystem_attachment_capability(filenames: Iterable[str | None]) -> str:
    """
    Runtime capability needed to deliver these filesystem attachments.

    :param filenames: Names of files delivered as files, e.g. ``["a.zip"]``.
    :returns: :data:`CAP_FILESYSTEM_ATTACHMENT_DELIVERY` when any name is
        outside the legacy extensions, else :data:`CAP_FILESYSTEM_ATTACHMENTS`.
    """
    if all(
        filename is not None
        and PurePath(filename).suffix.lower() in _LEGACY_FILESYSTEM_ATTACHMENT_EXTENSIONS
        for filename in filenames
    ):
        return CAP_FILESYSTEM_ATTACHMENTS
    return CAP_FILESYSTEM_ATTACHMENT_DELIVERY


def inline_filesystem_attachment_name(
    content: object,
    requires: Callable[[str, str | None], bool] | None = None,
) -> str | None:
    """
    Filename of the first attachment requiring filesystem tools with inline bytes.

    These files must arrive as uploaded ``file_id`` references, so the
    upload route's harness, denylist, and quota checks run before any bytes
    reach the sandbox.

    :param content: A message's content blocks.
    :param requires: Deployment check given a filename and its data-URI MIME
        type, applied in addition to the default extensions. An unnamed block
        is checked as ``attachment`` plus its MIME type's extension, e.g.
        ``"attachment.gz"``.
    :returns: The offending filename, e.g. ``"payload.zip"``, the MIME type of
        an unnamed one, e.g. ``"application/gzip"``, or ``None``.
    """
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict):
            continue
        data_uri = block.get("file_data") or block.get("image_url")
        if not data_uri:
            continue
        mime = _data_uri_mime(data_uri)
        filename = block.get("filename")
        if isinstance(filename, str):
            name = filename
        elif mime is not None:
            # Extension-based policies need a name; only the MIME says what these bytes are.
            name = f"attachment{_extension_for_mime(mime)}"
        else:
            continue
        if requires_filesystem(name) or (requires is not None and requires(name, mime)):
            return filename if isinstance(filename, str) else mime
    return None


# Filesystem types that ``mimetypes.guess_extension`` can't name: it treats
# compression as an encoding, and has no SQLite type.
_MIME_EXTENSIONS: dict[str, str] = {
    "application/gzip": ".gz",
    "application/x-gzip": ".gz",
    "application/x-bzip2": ".bz2",
    "application/x-xz": ".xz",
    "application/x-compress": ".Z",
    "application/vnd.sqlite3": ".sqlite",
    "application/x-sqlite3": ".sqlite",
}


def _extension_for_mime(mime: str) -> str:
    """Return an extension for *mime*, e.g. ``".bz2"``, or ``""`` when unknown."""
    return _MIME_EXTENSIONS.get(mime.lower()) or mimetypes.guess_extension(mime) or ""


def _data_uri_mime(data_uri: object) -> str | None:
    """Return a data URI's MIME type, or ``None`` when it isn't one."""
    if not isinstance(data_uri, str) or not data_uri.startswith("data:"):
        return None
    try:
        return parse_data_uri(data_uri).mime_type or None
    except ValueError:
        return None


def attachment_cache_dir(bridge_dir: Path) -> Path:
    """Return the local attachment cache for a native session's bridge.

    The bridge path identifies the session across live turns and resume rebuilds.
    All harnesses share ``~/.omnigent/attachments/`` (or ``OMNIGENT_DATA_DIR``).
    """
    key = hashlib.sha256(os.fsencode(bridge_dir.resolve())).hexdigest()[:32]
    return data_dir().resolve() / "attachments" / key


def _terminal_attachment_context_path(session_id: str) -> Path:
    return data_dir() / "terminal-pastes" / session_id


def terminal_attachment_cache_dir(session_id: str) -> Path:
    return attachment_cache_dir(_terminal_attachment_context_path(session_id))


def cache_terminal_attachment(block: Mapping[str, object], session_id: str) -> Path | None:
    """Keep pasted image paths valid across terminal reconnects until session deletion."""
    mime_type = _data_uri_mime(block.get("image_url") or block.get("file_data"))
    if mime_type is not None and mime_type.startswith("image/"):
        # Claude's image-path parser does not accept shell-escaped quotes.
        block = {**block, "filename": f"image{_extension_for_mime(mime_type)}"}
    return materialize_attachment(block, _terminal_attachment_context_path(session_id))


def materialize_attachment(block: Mapping[str, object], bridge_dir: Path) -> Path | None:
    """
    Decode an attachment into the session's cache outside the working directory.

    The artifact store retains the original upload. Local copies are recreated
    when rebuilding history. Files are never extracted or made executable.

    :param block: A content block dict with ``type`` of
        ``"input_image"`` or ``"input_file"``. Expected to carry a
        resolved data URI in ``image_url`` or ``file_data``,
        e.g. ``"data:image/png;base64,iVBOR..."``. May also carry a
        ``filename``, e.g. ``"diagram.png"``.
    :param bridge_dir: Session bridge path, used to identify its attachment cache.
    :returns: Path to the written file, or ``None`` if the block could
        not be materialized (missing data URI, decode error).
    """
    decoded = _decode_attachment_block(block)
    if decoded is None:
        return None
    raw_bytes, filename = decoded
    return _write_attachment(attachment_cache_dir(bridge_dir), filename, raw_bytes)


# Workspace folder holding uploads too large to inline, relative to the
# session's working directory so the agent's file tools can open them.
WORKSPACE_ATTACHMENT_DIR = PurePath(".omnigent", "uploads")

# Text uploads above this many raw bytes are delivered to the workspace.
TEXT_INLINE_BUDGET_BYTES: int = 512 * 1024

# Keeps uploads out of version control when the workspace is a repository.
_WORKSPACE_ATTACHMENT_GITIGNORE = b"*\n"


def materialize_workspace_attachment(
    filename: str | None, raw_bytes: bytes, workspace: Path
) -> Path | None:
    """
    Write an upload under the session workspace for the agent's file tools.

    Uses the same safe naming and no-follow writes as
    :func:`materialize_attachment`, so a repository cannot redirect the write
    through a planted symlink.

    :param filename: The upload's name, e.g. ``"export.csv"``; any directory
        part is dropped. ``None`` gets a generated name.
    :param raw_bytes: The file contents to write.
    :param workspace: Absolute session working directory, e.g. ``Path("/repo")``.
    :returns: Path to the written file under :data:`WORKSPACE_ATTACHMENT_DIR`,
        or ``None`` when it could not be written.
    """
    if not workspace.is_dir():
        # Creating the uploads folder would bring back a workspace that was removed.
        return None
    # Named by content when unnamed, so replaying history reuses the same file.
    default = f"attachment_{hashlib.sha256(raw_bytes).hexdigest()[:12]}.txt"
    # A dot-named upload would be masked by sandboxes that hide nested dotfiles.
    name = _safe_attachment_filename(filename, default).lstrip(".") or default
    return _write_attachment(workspace / WORKSPACE_ATTACHMENT_DIR, name, raw_bytes, gitignore=True)


def workspace_attachment_reference_line(
    path: Path,
    *,
    filename: str,
    media_type: str,
    size_bytes: int,
    line_count: int,
    long_lines: bool = False,
) -> str:
    """
    Model-facing line that points at an upload delivered to the workspace.

    Opens with the ``[Attached: <path>]`` shape :func:`attachment_reference_line`
    uses, so transcript consumers recognize it.

    :param path: Where the upload was written, e.g. ``Path("/repo/.omnigent/uploads/a.csv")``.
    :param filename: The upload's name as the user sent it, e.g. ``"a.csv"``.
    :param media_type: The upload's MIME type, e.g. ``"text/csv"``.
    :param size_bytes: The written file's size in bytes.
    :param line_count: The file's line count, to help page through it.
    :param long_lines: Whether some lines are too long to read whole, so the
        agent reads byte ranges instead.
    :returns: The reference text.
    """
    name = _FILENAME_UNSAFE.sub("_", filename)
    media_type = _FILENAME_UNSAFE.sub("_", media_type)
    how_to_read = (
        "Some of its lines are very long, so read byte ranges with sys_os_shell "
        "(for example head -c or dd) instead of whole lines."
        if long_lines
        else "Read it with sys_os_read, using offset and limit to page through it."
    )
    return (
        f"[Attached: {path}]\n"
        f"The user attached {name} ({media_type}, {size_bytes:,} bytes, "
        f"{line_count:,} lines). It is too large to include in this message, so it "
        f"was saved at the path above. {how_to_read}"
    )


def _write_attachment(
    attachments_dir: Path, filename: str, raw_bytes: bytes, *, gitignore: bool = False
) -> Path | None:
    """
    Write *raw_bytes* as *filename* inside *attachments_dir* without following symlinks.

    :param attachments_dir: Destination; its parent is created when missing.
    :param filename: Safe base filename, e.g. ``"diagram.png"``.
    :param raw_bytes: Decoded attachment payload.
    :param gitignore: Also place a ``.gitignore`` ignoring the folder's contents,
        before the upload so an upload named ``.gitignore`` cannot take its place.
    :returns: The written path, or ``None`` when the write was refused or failed.
    """
    if filename in (".", "..") or os.sep in filename:
        return None
    if not _no_follow_writes_supported():
        # Without no-follow writes a planted symlink could redirect the file.
        _logger.warning("Cannot write attachments safely on this platform")
        return None
    try:
        attachments_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_fd = os.open(attachments_dir.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with contextlib.suppress(FileExistsError):
                os.mkdir(attachments_dir.name, mode=0o700, dir_fd=root_fd)
            dir_fd = os.open(
                attachments_dir.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=root_fd,
            )
        finally:
            os.close(root_fd)
    except (OSError, ValueError):
        _logger.warning("Refusing to materialize into %s", attachments_dir, exc_info=True)
        return None
    try:
        if (
            gitignore
            and _place_no_follow(dir_fd, ".gitignore", _WORKSPACE_ATTACHMENT_GITIGNORE) != "placed"
        ):
            # Without the ignore rule the upload could be staged into the repository.
            _logger.warning(
                "Refusing to materialize into %s without its .gitignore", attachments_dir
            )
            return None
        stem, suffix = os.path.splitext(filename)
        digest = hashlib.sha256(raw_bytes).hexdigest()[:12]
        for name in (filename, f"{stem}_{digest}{suffix}"):
            outcome = _place_no_follow(dir_fd, name, raw_bytes)
            if outcome == "symlink":
                _logger.warning("Refusing to write through symlink %s", attachments_dir / name)
                return None
            if outcome == "placed":
                return attachments_dir / name
        _logger.warning("Attachment names for %s already hold other content", filename)
        return None
    except (OSError, ValueError):
        _logger.warning("Failed to materialize attachment %s", filename, exc_info=True)
        return None
    finally:
        os.close(dir_fd)


def _decode_attachment_block(block: Mapping[str, object]) -> tuple[bytes, str] | None:
    """
    Decode a block's data URI and derive a safe base filename for it.

    :param block: Attachment content block (see
        :func:`materialize_attachment`).
    :returns: ``(raw_bytes, filename)`` where *filename* carries no
        directory components and no marker-breaking characters, or ``None``
        when the block has no usable data URI.
    """
    data_uri = block.get("image_url") or block.get("file_data")
    if not isinstance(data_uri, str) or not data_uri.startswith("data:"):
        if block.get("file_id"):
            _logger.error(
                "Native executor received unresolved file_id %s — "
                "content resolver may not have run",
                block["file_id"],
            )
        return None

    decoded = decode_data_uri(data_uri)
    if decoded is None:
        _logger.warning("Failed to decode data URI for attachment")
        return None
    raw_bytes, mime_type = decoded

    ext = MIME_TO_EXT.get(mime_type, "")
    default = f"attachment_{uuid.uuid4().hex[:8]}{ext}"
    return raw_bytes, _safe_attachment_filename(block.get("filename"), default)


def _safe_attachment_filename(filename: object, default: str) -> str:
    """
    Reduce a client-supplied filename to a base name safe to write and quote.

    :param filename: The upload's name, e.g. ``"../../etc/passwd"``.
    :param default: Name used when *filename* is missing or empty.
    :returns: A name with no directory part and no marker-breaking
        characters, e.g. ``"passwd"``.
    """
    # ``.name`` drops any directory part, so "../../etc/passwd" becomes
    # "passwd" and a traversal attempt can't escape the destination dir.
    name = Path(filename).name if isinstance(filename, str) and filename else ""
    name = _FILENAME_UNSAFE.sub("_", name or default)
    stem, suffix = os.path.splitext(name)
    if len(suffix) > _MAX_FILENAME_SUFFIX_CHARS:
        stem, suffix = name, ""
    # Leaves room under the 255-byte name limit for the collision digest.
    room = _MAX_FILENAME_BYTES - len(suffix.encode())
    stem = stem.encode()[:room].decode("utf-8", errors="ignore")
    return f"{stem}{suffix}" or default


def _no_follow_writes_supported() -> bool:
    """
    Whether this platform has the primitives :func:`_write_attachment` relies on.

    Windows lacks ``O_NOFOLLOW``, ``O_DIRECTORY`` and ``dir_fd`` support.

    :returns: ``True`` when attachments can be written without following symlinks.
    """
    return all(
        hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "fchmod")
    ) and all(function in os.supports_dir_fd for function in (os.open, os.mkdir, os.unlink))


def _place_no_follow(
    dir_fd: int, name: str, raw_bytes: bytes
) -> Literal["placed", "taken", "symlink"]:
    """
    Reuse or create *name* under *dir_fd* without following symlinks.

    :param dir_fd: No-follow descriptor for the attachments directory.
    :param name: Base filename, no directory components.
    :param raw_bytes: Decoded attachment payload.
    :returns: ``"placed"`` when the name now holds *raw_bytes* (freshly
        created, or an identical regular file reused with its execute bits
        cleared); ``"taken"`` when it holds other content, is not a regular
        file, or is an executable hardlinked elsewhere; ``"symlink"`` when it
        is a symlink.
    :raises OSError: When writing a new file fails part-way.
    """
    try:
        # O_NONBLOCK keeps a FIFO planted at the name from hanging the open.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return _create_no_follow(dir_fd, name, raw_bytes)
    except OSError as exc:
        return "symlink" if exc.errno == errno.ELOOP else "taken"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(raw_bytes):
            return "taken"
        if _read_fd(fd, info.st_size) != raw_bytes:
            return "taken"
        mode = stat.S_IMODE(info.st_mode)
        if not mode & 0o111:
            return "placed"
        # Clearing execute bits on a hardlink would also change the file it links to.
        if info.st_nlink > 1:
            return "taken"
        try:
            os.fchmod(fd, mode & ~0o111)
        except OSError:
            # A reused file must not stay executable; if the bits can't be
            # cleared, fall through to the collision name instead.
            return "taken"
        return "placed"
    finally:
        os.close(fd)


def _create_no_follow(
    dir_fd: int, name: str, raw_bytes: bytes
) -> Literal["placed", "taken", "symlink"]:
    """
    Create *name* exclusively under *dir_fd* and write *raw_bytes* to it.

    :param dir_fd: No-follow descriptor for the attachments directory.
    :param name: Base filename, no directory components.
    :param raw_bytes: Decoded attachment payload.
    :returns: ``"placed"`` on success; ``"taken"`` when something appeared at
        the name first; ``"symlink"`` when that something is a symlink.
    :raises OSError: When the write fails; the partial file is removed.
    """
    try:
        # Private, non-executable files; existing entries are never overwritten.
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd
        )
    except FileExistsError:
        return "taken"
    except OSError as exc:
        return "symlink" if exc.errno == errno.ELOOP else "taken"
    try:
        view = memoryview(raw_bytes)
        while view:
            view = view[os.write(fd, view) :]
    except OSError:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=dir_fd)
        raise
    os.close(fd)
    return "placed"


def _read_fd(fd: int, size: int) -> bytes:
    """
    Read exactly *size* bytes from *fd*, stopping early at end of file.

    :param fd: Open file descriptor positioned at the start.
    :param size: Number of bytes to read.
    :returns: The bytes read.
    """
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 1024 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


# Regex source matching the exact line unresolved_attachment_marker() emits.
# Consumers (title synthesis, TUI forwarders) compose their marker-matching
# patterns from this so the shapes cannot drift apart.
UNRESOLVED_ATTACHMENT_MARKER_PATTERN = r"\[Attachment [^\]]+ could not be loaded\]"

# TUI forwarders strip local file paths from mirrored chat bubbles.
# Codex's binary file inputs also use the "[Attached file: ...]" shape.
# Only absolute paths are materialized uploads; a workspace-relative marker is
# an inline "@file" mention from the web composer and stays in the sentence.
ATTACHMENT_MARKER_STRIP_PATTERN = (
    r"\[Attached(?: file)?: (?:/|[A-Za-z]:[\\/]|\\\\)[^\]]*\]"
    rf"|{UNRESOLVED_ATTACHMENT_MARKER_PATTERN}"
)


def unresolved_attachment_marker(block: Mapping[str, object]) -> str:
    """
    Visible placeholder for an attachment that could not be loaded.

    Callers emit this in place of the usual path reference when
    :func:`materialize_attachment` fails, so the model (and the mirrored
    transcript) sees that an attachment was lost instead of silently
    receiving nothing and hallucinating its content.

    :param block: The content block that failed to materialize. Named by
        its ``filename``, falling back to ``file_id`` then ``"attachment"``,
        with marker-breaking characters replaced by ``_``.
    :returns: Marker line, e.g.
        ``"[Attachment photo.png could not be loaded]"``. Always matches
        :data:`UNRESOLVED_ATTACHMENT_MARKER_PATTERN`.
    """
    name = str(block.get("filename") or block.get("file_id") or "attachment")
    return f"[Attachment {_MARKER_UNSAFE.sub('_', name)} could not be loaded]"


def attachment_reference_line(block: Mapping[str, object], bridge_dir: Path) -> str:
    """
    Materialize *block* and return the transcript line referencing it.

    The line shape is load-bearing: TUI forwarders and title seeding
    (``omnigent/entities/conversation.py``) match it via
    :data:`ATTACHMENT_MARKER_STRIP_PATTERN`.

    :param block: Attachment content block (see
        :func:`materialize_attachment`).
    :param bridge_dir: Session bridge path identifying the attachment cache.
    :returns: ``"[Attached: <path>]"`` on success, else the visible
        marker from :func:`unresolved_attachment_marker`.
    """
    path = materialize_attachment(block, bridge_dir)
    if path is not None:
        return f"[Attached: {path}]"
    return unresolved_attachment_marker(block)


def has_unresolved_file_id(block: Mapping[str, object]) -> bool:
    """
    True if *block* carries a ``file_id`` no resolver has inlined yet.

    :param block: Message content block dict.
    :returns: Whether the block still needs :func:`resolve_file_id_block`.
    """
    file_id = block.get("file_id")
    if not isinstance(file_id, str) or not file_id:
        return False
    data_uri = block.get("image_url") or block.get("file_data")
    return not (isinstance(data_uri, str) and data_uri.startswith("data:"))


def resize_notice(source_metadata: object) -> str | None:
    """
    Model-facing note that an uploaded image was downscaled, or ``None``.

    The single source of truth for the resize-notice wording, shared by
    every attachment-resolution path (the in-process resolver in
    ``omnigent.runtime.content_resolver`` and the runner/native-harness
    resolver in :func:`resolve_file_id_block`) so the two never drift.

    :param source_metadata: A stored file's ``source_metadata`` dict (see
        :class:`omnigent.entities.file.StoredFile`). A downscaled image
        carries the pre-downscale ``width`` / ``height``.
    :returns: The notice text when the image was downscaled, else ``None``
        (passthrough images, non-images, or absent metadata).
    """
    dimensions = resize_dimensions(source_metadata)
    if dimensions is None:
        return None
    width, height = dimensions["width"], dimensions["height"]
    return (
        f"Note: the attached image was downscaled from {width}×{height} px to fit "
        "size limits, so you are viewing a lower-resolution version. Ask the user "
        "for a crop of the original if you need finer detail — re-uploading the whole "
        "image would be downscaled the same way."
    )


def resize_dimensions(source_metadata: object) -> dict[str, int] | None:
    """Return positive integer image dimensions from stored metadata."""
    if not isinstance(source_metadata, Mapping):
        return None
    width, height = source_metadata.get("width"), source_metadata.get("height")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        return None
    return {"width": width, "height": height}


def reject_authored_framework_notices(content: object) -> object:
    """Reject reserved context blocks in authored message content."""
    if isinstance(content, dict):
        if content.get("type") == FRAMEWORK_NOTICE_BLOCK_TYPE:
            raise ValueError("Framework notice blocks are reserved for attachment resolution")
        for value in content.values():
            reject_authored_framework_notices(value)
    elif isinstance(content, list):
        for value in content:
            reject_authored_framework_notices(value)
    return content


def framework_notice_block(source_metadata: Mapping[str, object]) -> dict[str, object]:
    """Build transient model context that must not become user text."""
    return {"type": FRAMEWORK_NOTICE_BLOCK_TYPE, "source_metadata": dict(source_metadata)}


def framework_text_notice_block(text: str) -> dict[str, object]:
    """Carry server-written context beside a message, never inside its text."""
    # Not ``text``: content flattening, here and on older hosts, must skip it.
    return {"type": FRAMEWORK_NOTICE_BLOCK_TYPE, "context": text}


def framework_notices(content: object, *, written: bool = True) -> list[str]:
    """Extract transient framework notices from structured content.

    :param written: Include server-written notices, such as the sender; ``False``
        keeps only attachment notices.
    """
    if not isinstance(content, list):
        return []
    notices: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != FRAMEWORK_NOTICE_BLOCK_TYPE:
            continue
        server_text = block.get("context")
        if isinstance(server_text, str):
            if written:
                notices.append(server_text)
            continue
        text = resize_notice(block.get("source_metadata"))
        if text:
            notices.append(text)
    return notices


def expand_framework_notices(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Render structured notices as system context at a provider boundary."""
    result: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            result.append(message)
            continue
        visible_content = [
            block
            for block in content
            if not isinstance(block, dict) or block.get("type") != FRAMEWORK_NOTICE_BLOCK_TYPE
        ]
        if len(visible_content) == len(content):
            result.append(message)
            continue
        result.extend(
            {"role": "system", "content": [{"type": "input_text", "text": notice}]}
            for notice in framework_notices(content)
        )
        if visible_content or not content:
            result.append({**message, "content": visible_content})
    return result


def codex_resize_metadata_path(path: Path, source_metadata: object) -> Path:
    """Encode resize metadata in a persistent attachment-cache alias."""
    dimensions = resize_dimensions(source_metadata)
    if dimensions is None:
        return path
    width, height = dimensions["width"], dimensions["height"]
    try:
        alias = path.with_name(
            f"{path.stem[:80]}_{hashlib.sha256(path.read_bytes()).hexdigest()[:12]}"
            f"__omnigent-downscaled-from-{width}x{height}"
            f"-request-crop-for-fine-detail{path.suffix}"
        )
        if not alias.exists():
            temporary = alias.with_name(f".{uuid.uuid4().hex}.tmp")
            try:
                shutil.copyfile(path, temporary)
                temporary.replace(alias)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        _logger.warning("Failed to add resize metadata to Codex image path", exc_info=True)
        return path
    return alias


async def _read_attachment_resource(
    client: httpx.AsyncClient,
    path: str,
    *,
    session_id: str,
    stage: str,
    timeout_s: float,
) -> httpx.Response:
    """Retry transient GET failures within the enclosing attachment deadline."""
    for attempt in range(1, _ATTACHMENT_READ_ATTEMPTS + 1):
        try:
            response = await client.get(path, timeout=timeout_s)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            retryable = status in _ATTACHMENT_RETRY_STATUSES or isinstance(
                exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
            )
            if not retryable or attempt == _ATTACHMENT_READ_ATTEMPTS:
                raise
            _logger.warning(
                "Retrying attachment %s read after transient failure",
                stage,
                extra=debug_event(
                    "native_attachment_read_retry",
                    session_id=session_id,
                    stage=stage,
                    attempt=attempt,
                    http_status=status,
                    exception_type=type(exc).__name__,
                ),
            )
            await asyncio.sleep(0.25 * 2 ** (attempt - 1))
        else:
            if attempt > 1:
                _logger.info(
                    "Attachment %s read recovered",
                    stage,
                    extra=debug_event(
                        "native_attachment_read_recovered",
                        session_id=session_id,
                        stage=stage,
                        attempts=attempt,
                    ),
                )
            return response
    raise AssertionError("attachment retry loop exited without a result")


async def resolve_file_id_block(
    block: Mapping[str, object],
    *,
    session_id: str,
    client: httpx.AsyncClient,
) -> tuple[dict[str, object], dict[str, int] | None] | None:
    """
    Fetch a ``file_id`` attachment's bytes and inline them as a data URI.

    Used wherever message content must be consumed away from the server's
    file store (the out-of-process runner, transcript rebuilds): the bytes
    are fetched back through the session-scoped file resource endpoints
    and inlined under ``image_url`` (images) or ``file_data`` (other
    files).

    :param block: Content block for which :func:`has_unresolved_file_id`
        is true.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param client: HTTP client pointed at the Omnigent server.
    :returns: ``(rebuilt_block, notice)`` — the block without ``file_id``,
        and source dimensions for a sibling framework block, or ``None``.
        Returns ``None`` (not a tuple) when the fetch failed, so callers
        keep the original block and a visible marker can surface downstream.
    """
    file_id = str(block.get("file_id"))
    base = (
        f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}"
        f"/resources/files/{urllib.parse.quote(file_id, safe='')}"
    )
    stage = "metadata"
    try:
        async with asyncio.timeout(_ATTACHMENT_RESOLVE_TIMEOUT_S):
            meta_resp = await _read_attachment_resource(
                client, base, session_id=session_id, stage=stage, timeout_s=10.0
            )
            stage = "content"
            content_resp = await _read_attachment_resource(
                client, f"{base}/content", session_id=session_id, stage=stage, timeout_s=30.0
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        _logger.warning(
            "Attachment %s read failed",
            stage,
            extra=debug_event(
                "native_attachment_read_failed",
                session_id=session_id,
                stage=stage,
                http_status=exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None,
                exception_type=type(exc).__name__,
                deadline_exceeded=isinstance(exc, TimeoutError),
            ),
        )
        return None

    try:
        parsed = meta_resp.json() if meta_resp.content else {}
    except ValueError:
        parsed = None
    meta = parsed if isinstance(parsed, dict) else {}
    if meta_resp.content and not meta:
        # Unusable metadata only costs the media-type hint; the content
        # response's Content-Type header still provides it.
        _logger.warning(
            "unusable file metadata for file_id=%s in session=%s; "
            "falling back to the content headers",
            file_id,
            session_id,
        )
    content_type = meta.get("content_type")
    if not isinstance(content_type, str) or not content_type:
        content_type = content_resp.headers.get("content-type") or "application/octet-stream"
    # Strip any charset suffix: data URIs need the media type hint.
    content_type = content_type.split(";", 1)[0]
    encoded = base64.b64encode(content_resp.content).decode("ascii")
    new_block = {k: v for k, v in block.items() if k not in ("file_id", DELIVERY_KEY)}
    stored_name = meta.get("name")
    if isinstance(stored_name, str) and stored_name:
        # The stored name decides delivery. The block's own filename comes from
        # the client and could steer an upload past the upload checks.
        new_block["filename"] = stored_name
    resource_metadata = meta.get("metadata")
    source_metadata = (
        resource_metadata.get("source_metadata")
        if isinstance(resource_metadata, Mapping)
        else None
    )
    delivery = source_metadata.get(DELIVERY_KEY) if isinstance(source_metadata, Mapping) else None
    if delivery in (FILESYSTEM_DELIVERY, INLINE_DELIVERY):
        new_block[DELIVERY_KEY] = delivery
    notice: dict[str, int] | None = None
    if block.get("type") == "input_image":
        new_block["image_url"] = f"data:{content_type};base64,{encoded}"
        notice = resize_dimensions(source_metadata)
    else:
        new_block["file_data"] = f"data:{content_type};base64,{encoded}"
    return new_block, notice


async def resolve_session_item_file_references(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Inline ``file_id`` attachment blocks in rebuilt history as base64 data URIs.

    Message items come back from the server with the upload's raw ``file_id``.
    A cold-resume rebuild runs where no file/artifact stores exist, so bytes are
    fetched back through the session file endpoints, as for a live turn. A failed
    fetch is non-fatal: the block stays unresolved and surfaces a visible marker.

    :param client: HTTP client pointed at the Omnigent server.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param items: Flat API item dicts from ``GET /v1/sessions/{id}/items``.
    :returns: The same items with resolvable attachment blocks rewritten
        to carry ``image_url`` / ``file_data`` data URIs.
    """
    messages: list[dict[str, Any]] = []
    for item in items:
        if item.get("type") == "compaction":
            snapshot = item.get("compacted_messages")
            if isinstance(snapshot, list):
                messages.extend(message for message in snapshot if isinstance(message, dict))
        else:
            messages.append(item)
    for item in messages:
        content = item.get("content")
        if item.get("type") != "message" or not isinstance(content, list):
            continue
        resolved_content: list[object] = []
        for block in content:
            if not (isinstance(block, dict) and has_unresolved_file_id(block)):
                resolved_content.append(block)
                continue
            result = await resolve_file_id_block(block, session_id=session_id, client=client)
            if result is None:
                resolved_content.append(block)
                continue
            new_block, notice = result
            resolved_content.append(new_block)
            if notice is not None:
                resolved_content.append(framework_notice_block(notice))
        item["content"] = resolved_content
    return items
