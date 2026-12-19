"""Pixel limits for every path that decodes an untrusted image.

Kept free of heavy imports so the sandbox helper can use them too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image

# Decompression-bomb / memory guard on a format we must decode at full size
# (PNG/WebP/GIF have no scale-decode). A decoded RGBA frame is 4 bytes/px, so
# this caps that raw allocation (32 MP ≈ 128 MB). 32 MP still covers 8K
# screenshots and ~24 MP camera photos.
IMAGE_MAX_DECODED_PIXELS: int = 32 * 1024 * 1024

# JPEG/MPO decode at a reduced DCT scale via Image.draft(), so a large source
# never fully materializes — a higher source ceiling is safe (and welcome: phone
# photos are large JPEGs). The actual decode is bounded by the post-draft check
# against IMAGE_MAX_DECODED_PIXELS; this is a sanity limit on the declared
# header. Kept under Pillow's own MAX_IMAGE_PIXELS (~89.5 MP) so opening a valid
# large photo doesn't emit its "decompression bomb" warning into server logs.
IMAGE_MAX_SOURCE_PIXELS: int = 80 * 1024 * 1024

# Pillow formats whose decoder honours draft() scale-down (so the source cap,
# not the decoded cap, applies). MPO is multi-picture JPEG.
DRAFTABLE_IMAGE_FORMATS: frozenset[str] = frozenset({"JPEG", "MPO"})


def exceeds_source_pixel_cap(image: Image) -> bool:
    """Return whether *image*'s header dimensions exceed the cap for its format.

    Call before ``getexif()``: Pillow decodes a whole PNG to find its EXIF.
    """
    cap = (
        IMAGE_MAX_SOURCE_PIXELS
        if image.format in DRAFTABLE_IMAGE_FORMATS
        else IMAGE_MAX_DECODED_PIXELS
    )
    return image.width * image.height > cap


def pixel_limit_message(width: int, height: int) -> str:
    """Return the refusal message for an image over its pixel cap, naming both limits."""
    return (
        f"Image too large ({width}x{height}, {_megapixels(width * height)}; "
        f"limit {_megapixels(IMAGE_MAX_DECODED_PIXELS)} for PNG, GIF and WebP, "
        f"{_megapixels(IMAGE_MAX_SOURCE_PIXELS)} for JPEG)."
    )


def _megapixels(pixels: int) -> str:
    return f"{pixels / 1_000_000:.1f} MP"
