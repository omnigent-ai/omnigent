"""Image values shared by native harnesses, transcript forwarders and session file routes."""

import hashlib
import uuid
from dataclasses import dataclass

from omnigent.util.json_types import JsonObject

IMAGE_REFERENCE_HEADER = "X-Omnigent-Deduplicate-Image"


@dataclass(frozen=True)
class NativeUserInput:
    """User text plus host image paths that are pasted before it."""

    text: str = ""
    image_paths: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.text or self.image_paths)


def image_file_id(session_id: str, content: bytes) -> str:
    """Keep image references stable across retries and scoped to one session."""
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
