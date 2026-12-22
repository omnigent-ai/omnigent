"""Image values shared by native harnesses, transcript forwarders and session routes."""

import contextlib
import hashlib
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omnigent.util.json_types import JsonObject

# Response header carrying the server's current ``claude_native_images`` value ("1" or "0")
# on its replies to mirrored transcript items, so a forwarder hears a flip with no read.
CLAUDE_NATIVE_IMAGES_HEADER = "X-Omnigent-Claude-Native-Images"


@dataclass(frozen=True)
class NativeUserInput:
    """User text plus host image paths that are pasted before it."""

    text: str = ""
    image_paths: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.text or self.image_paths)


# Rewritten in a Claude bridge directory with a fresh token whenever images recorded for
# native delivery are pasted, which the server records only while ``claude_native_images``
# is on. A token, not a time, so a paste is never read as older than one before it.
_NATIVE_IMAGES_DELIVERED = "native_images_delivered"


def record_native_images_delivered(bridge_dir: Path) -> None:
    """Note that images recorded for native delivery were just pasted into Claude Code."""
    marker = bridge_dir / _NATIVE_IMAGES_DELIVERED
    staged = marker.with_name(f".{marker.name}.{uuid.uuid4().hex}")
    # A lost note only leaves this message's image-only echo unmirrored while the flag is off.
    with contextlib.suppress(OSError):
        staged.write_text(uuid.uuid4().hex, encoding="utf-8")
        staged.replace(marker)
    with contextlib.suppress(OSError):
        staged.unlink(missing_ok=True)


def restore_native_images_delivered(bridge_dir: Path, token: str) -> None:
    """Put back the token a paste replaced, e.g. ``""`` for none, when its submit failed."""
    marker = bridge_dir / _NATIVE_IMAGES_DELIVERED
    with contextlib.suppress(OSError):
        if token:
            marker.write_text(token, encoding="utf-8")
        else:
            marker.unlink(missing_ok=True)


def native_images_delivery_token(bridge_dir: Path) -> str:
    """The token of the last native-image paste, or ``""`` when none was recorded."""
    try:
        return (bridge_dir / _NATIVE_IMAGES_DELIVERED).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def image_file_id(session_id: str, content: bytes) -> str:
    """Id of a session's first upload of these image bytes, so a retry or an echo finds it."""
    digest = hashlib.sha256(content).hexdigest()
    return uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent-session-image:{session_id}:{digest}").hex


def input_image_from_base64(media_type: object, data: object) -> JsonObject | None:
    """Build an ``input_image`` block from a transcript's base64 image source."""
    if (
        isinstance(media_type, str)
        and media_type.startswith("image/")
        and isinstance(data, str)
        and data
    ):
        return {"type": "input_image", "image_url": f"data:{media_type};base64,{data}"}
    return None


# Claude Code's composer label for an attached image, e.g. ``[Image #2]``.
IMAGE_LABEL_PREFIX = "[Image #"
_IMAGE_LABEL_RE = re.compile(rf"{re.escape(IMAGE_LABEL_PREFIX)}\d+\]\s*")
_IMAGE_LABELS_ONLY_RE = re.compile(rf"\s*(?:{re.escape(IMAGE_LABEL_PREFIX)}\d+\]\s*)+")


def is_image_labels_only(content: object) -> bool:
    """Whether *content* is text blocks holding only image labels, e.g. ``"[Image #1]"``."""
    return (
        isinstance(content, list)
        and bool(content)
        and all(
            isinstance(block, dict)
            and block.get("type") == "input_text"
            and isinstance(text := block.get("text"), str)
            and _IMAGE_LABELS_ONLY_RE.fullmatch(text) is not None
            for block in content
        )
    )


def strip_leading_image_labels(text: str, count: int) -> str:
    """Drop up to *count* image labels from the front of a recorded prompt."""
    offset = 0
    for _ in range(count):
        label = _IMAGE_LABEL_RE.match(text, offset)
        if label is None:
            break
        offset = label.end()
    return text[offset:]


def strip_image_labels(content: Sequence[Any], image_count: int) -> list[Any]:
    """Drop Claude Code's labels for *image_count* images from the text that opens a message."""
    blocks = list(content)
    for index, block in enumerate(blocks if image_count else []):
        text = block.get("text") if isinstance(block, dict) else None
        if isinstance(block, dict) and block.get("type") == "input_text" and isinstance(text, str):
            stripped = strip_leading_image_labels(text, image_count)
            if stripped:
                blocks[index] = {**block, "text": stripped}
            else:
                del blocks[index]
            break
    return blocks
