"""Unit tests for the shared image pixel limits."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from omnigent.util import image_limits
from omnigent.util.image_limits import exceeds_source_pixel_cap, pixel_limit_message


def _open(image_format: str) -> Image.Image:
    buffer = BytesIO()
    Image.new("RGB", (20, 20)).save(buffer, format=image_format)
    return Image.open(BytesIO(buffer.getvalue()))


@pytest.mark.parametrize(
    ("image_format", "expected"),
    [("PNG", True), ("GIF", True), ("WEBP", True), ("JPEG", False)],
)
def test_exceeds_source_pixel_cap_between_caps_depends_on_format(
    image_format: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 400 px: over the decoded cap, under the source cap.
    monkeypatch.setattr(image_limits, "IMAGE_MAX_DECODED_PIXELS", 100)
    monkeypatch.setattr(image_limits, "IMAGE_MAX_SOURCE_PIXELS", 1000)
    with _open(image_format) as image:
        assert exceeds_source_pixel_cap(image) is expected


@pytest.mark.parametrize("image_format", ["PNG", "JPEG"])
def test_exceeds_source_pixel_cap_false_under_both_caps(
    image_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(image_limits, "IMAGE_MAX_DECODED_PIXELS", 400)
    monkeypatch.setattr(image_limits, "IMAGE_MAX_SOURCE_PIXELS", 400)
    with _open(image_format) as image:
        assert exceeds_source_pixel_cap(image) is False


@pytest.mark.parametrize("image_format", ["PNG", "JPEG"])
def test_exceeds_source_pixel_cap_true_over_both_caps(
    image_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(image_limits, "IMAGE_MAX_DECODED_PIXELS", 100)
    monkeypatch.setattr(image_limits, "IMAGE_MAX_SOURCE_PIXELS", 100)
    with _open(image_format) as image:
        assert exceeds_source_pixel_cap(image) is True


def test_pixel_limit_message_names_size_and_both_limits() -> None:
    assert pixel_limit_message(8000, 8000) == (
        "Image too large (8000x8000, 64.0 MP; "
        "limit 33.6 MP for PNG, GIF and WebP, 83.9 MP for JPEG)."
    )


def test_pixel_limit_message_follows_the_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_limits, "IMAGE_MAX_DECODED_PIXELS", 100_000)
    monkeypatch.setattr(image_limits, "IMAGE_MAX_SOURCE_PIXELS", 2_000_000)
    assert pixel_limit_message(20, 20) == (
        "Image too large (20x20, 0.0 MP; limit 0.1 MP for PNG, GIF and WebP, 2.0 MP for JPEG)."
    )
