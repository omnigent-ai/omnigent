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


# Touched in a Claude bridge directory whenever images recorded for native delivery are
# pasted, which the server records only while ``claude_native_images`` is on.
_NATIVE_IMAGES_DELIVERED = "native_images_delivered"


def record_native_images_delivered(bridge_dir: Path) -> None:
    """Note that images recorded for native delivery were just pasted into Claude Code."""
    # Only a hint to the transcript forwarder; its next stamped reply also says on.
    with contextlib.suppress(OSError):
        (bridge_dir / _NATIVE_IMAGES_DELIVERED).touch()


def native_images_delivered_at(bridge_dir: Path) -> float | None:
    """When images recorded for native delivery were last pasted, or ``None``."""
    try:
        return (bridge_dir / _NATIVE_IMAGES_DELIVERED).stat().st_mtime
    except OSError:
        return None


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
