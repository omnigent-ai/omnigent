"""Read an image file, resized for the model, for the agent read tool.

Mirrors Claude Code's ``Read`` for PNG, JPEG, GIF and WebP: the image comes
back as an image block, downscaled to the size Claude keeps so a large photo
or screenshot cannot flood the model's context.
"""

from __future__ import annotations

import base64
import io
import math
import warnings
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.inner.os_env_pdf import (
    PDF_MAX_RESULT_BYTES_PER_READ,
    PDF_PNG_MAX_BYTES,
    PDF_RENDER_MAX_EDGE_PX,
    PDF_RENDER_MAX_PIXELS,
)
from omnigent.util.image_limits import (
    DRAFTABLE_IMAGE_FORMATS,
    IMAGE_MAX_DECODED_PIXELS,
    exceeds_source_pixel_cap,
    pixel_limit_message,
)
from omnigent.util.json_types import JsonObject

if TYPE_CHECKING:
    from PIL.Image import Image as PilImage

_LOSSY_QUALITY = 80

# Pillow formats allowed to decode each media type, so a mislabelled file cannot
# reach an unintended decoder.
_FORMATS_BY_MEDIA_TYPE: dict[str, list[str]] = {
    "image/png": ["PNG"],
    "image/jpeg": ["JPEG", "MPO"],
    "image/gif": ["GIF"],
    "image/webp": ["WEBP"],
}
_EXIF_ORIENTATION_TAG = 274
_EXIF_SWAPS_AXES = frozenset({5, 6, 7, 8})


class _ImageReadError(Exception):
    """An image the read tool refuses, with a message for the agent."""


def image_media_type(path: Path) -> str | None:
    """Return the media type of a PNG, JPEG, GIF or WebP file from its header, else ``None``."""
    with path.open("rb") as handle:
        header = handle.read(12)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def read_image(path: Path, media_type: str) -> JsonObject:
    """Return the image at *path*, downscaled to fit the model's size limits.

    An image that already fits is returned byte for byte. A larger or
    EXIF-rotated one is re-encoded upright and in colour as PNG, or as JPEG
    (WebP when it has transparency) once the PNG passes :data:`PDF_PNG_MAX_BYTES`.
    A re-encoded animation keeps only its first frame.

    :param media_type: The type from :func:`image_media_type`.
    :returns: ``{"path", "media_type", "image_base64", "width", "height",
        "original_width", "original_height"}`` with upright sizes, or ``{"error"}``.
    """
    from PIL import Image, UnidentifiedImageError

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path, formats=_FORMATS_BY_MEDIA_TYPE[media_type]) as image:
                if exceeds_source_pixel_cap(image):
                    raise _ImageReadError(pixel_limit_message(image.width, image.height))
                orientation = image.getexif().get(_EXIF_ORIENTATION_TAG, 1)
                original = (
                    (image.height, image.width)
                    if orientation in _EXIF_SWAPS_AXES
                    else (image.width, image.height)
                )
                scale = min(
                    1.0,
                    PDF_RENDER_MAX_EDGE_PX / max(original),
                    (PDF_RENDER_MAX_PIXELS / (original[0] * original[1])) ** 0.5,
                )
                if scale == 1 and orientation == 1 and _fits_result(path.stat().st_size):
                    return _result(path, media_type, path.read_bytes(), original, original)
                # Round down so the area cap holds; the epsilon keeps an exact edge cap intact.
                target = (
                    max(1, math.floor(original[0] * scale + 1e-6)),
                    max(1, math.floor(original[1] * scale + 1e-6)),
                )
                encoded, encoded_type = _reencode(
                    image, target, swap_axes=orientation in _EXIF_SWAPS_AXES
                )
    except _ImageReadError as exc:
        return {"error": str(exc)}
    except (
        OSError,
        ValueError,
        SyntaxError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        return {"error": f"Could not read image: {exc}"}
    if not _fits_result(len(encoded)):
        return {"error": f"Image exceeds the {PDF_MAX_RESULT_BYTES_PER_READ} byte result limit."}
    return _result(path, encoded_type, encoded, original, target)


def _reencode(image: PilImage, target: tuple[int, int], *, swap_axes: bool) -> tuple[bytes, str]:
    """Decode *image*, rotate it upright and resize it to *target*; return bytes and type.

    :param swap_axes: Whether the EXIF orientation stores the image sideways.
    :raises _ImageReadError: When the decoded bitmap would exceed the memory cap.
    """
    from PIL import Image, ImageOps

    if image.format in DRAFTABLE_IMAGE_FORMATS:
        # Decode at a reduced DCT scale so a large photo never fully materializes.
        image.draft("RGB", (target[1], target[0]) if swap_axes else target)
    if image.width * image.height > IMAGE_MAX_DECODED_PIXELS:
        raise _ImageReadError(f"Image too large to decode ({image.width}x{image.height}).")
    frame = ImageOps.exif_transpose(image)
    has_alpha = frame.has_transparency_data
    frame = frame.convert("RGBA" if has_alpha else "RGB")
    if frame.size != target:
        frame = frame.resize(target, Image.Resampling.LANCZOS)
    encoded = _encode(frame, "PNG")
    if len(encoded) <= PDF_PNG_MAX_BYTES:
        return encoded, "image/png"
    if has_alpha:
        return _encode(frame, "WEBP", quality=_LOSSY_QUALITY), "image/webp"
    return _encode(frame, "JPEG", quality=_LOSSY_QUALITY), "image/jpeg"


def _fits_result(byte_count: int) -> bool:
    """Return whether *byte_count* raw bytes fit the per-read base64 budget."""
    return (byte_count + 2) // 3 * 4 <= PDF_MAX_RESULT_BYTES_PER_READ


def _encode(image: PilImage, image_format: str, **params: object) -> bytes:
    """Return *image* encoded as *image_format*."""
    buffer = io.BytesIO()
    image.save(buffer, format=image_format, **params)
    return buffer.getvalue()


def _result(
    path: Path,
    media_type: str,
    data: bytes,
    original: tuple[int, int],
    size: tuple[int, int],
) -> JsonObject:
    """Build the read result for one image."""
    return {
        "path": str(path),
        "media_type": media_type,
        "image_base64": base64.b64encode(data).decode("ascii"),
        "width": size[0],
        "height": size[1],
        "original_width": original[0],
        "original_height": original[1],
    }
