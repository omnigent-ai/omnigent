"""Unit tests for image reading in the OS environment."""

from __future__ import annotations

import base64
import io
import os
from pathlib import Path

import pytest
from PIL import Image, ImageFile

from omnigent.inner import os_env_image
from omnigent.inner.os_env_image import image_media_type, read_image
from omnigent.inner.os_env_pdf import PDF_RENDER_MAX_EDGE_PX, PDF_RENDER_MAX_PIXELS
from omnigent.util import image_limits


def make_image(
    directory: Path,
    size: tuple[int, int],
    name: str = "shot.png",
    *,
    image_format: str = "PNG",
    mode: str = "RGB",
    color: tuple[int, ...] = (255, 0, 0),
    noise: bool = False,
    exif_orientation: int | None = None,
) -> Path:
    """Write a solid (or random-noise) image of *size* and return its path."""
    image = (
        Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode)))
        if noise
        else Image.new(mode, size, color)
    )
    params: dict[str, object] = {}
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[274] = exif_orientation
        params["exif"] = exif
    path = directory / name
    image.save(path, format=image_format, **params)
    return path


def _decode(result: dict[str, object]) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(str(result["image_base64"]))))


@pytest.mark.parametrize(
    ("image_format", "media_type"),
    [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("GIF", "image/gif"), ("WEBP", "image/webp")],
)
def test_image_media_type_detects_supported_formats(
    tmp_path: Path, image_format: str, media_type: str
) -> None:
    path = make_image(tmp_path, (4, 4), f"x.{image_format.lower()}", image_format=image_format)
    assert image_media_type(path) == media_type


def test_image_media_type_ignores_other_files(tmp_path: Path) -> None:
    bmp = make_image(tmp_path, (4, 4), "x.bmp", image_format="BMP")
    text = tmp_path / "notes.txt"
    text.write_text("hello\n")
    assert image_media_type(bmp) is None
    assert image_media_type(text) is None


def test_read_image_small_image_passes_through(tmp_path: Path) -> None:
    path = make_image(tmp_path, (40, 30))
    result = read_image(path, "image/png")
    assert base64.b64decode(str(result["image_base64"])) == path.read_bytes()
    assert (result["width"], result["height"]) == (40, 30)
    assert (result["original_width"], result["original_height"]) == (40, 30)


def test_read_image_downscales_large_image_in_colour(tmp_path: Path) -> None:
    result = read_image(make_image(tmp_path, (4000, 3000)), "image/png")
    image = _decode(result)
    assert max(image.size) <= PDF_RENDER_MAX_EDGE_PX
    assert image.width * image.height <= PDF_RENDER_MAX_PIXELS
    assert image.size == (result["width"], result["height"])
    assert (result["original_width"], result["original_height"]) == (4000, 3000)
    red, green, blue = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
    assert red > 200 and green < 50 and blue < 50


def test_read_image_wide_image_capped_by_edge(tmp_path: Path) -> None:
    result = read_image(make_image(tmp_path, (3200, 100)), "image/png")
    assert (result["width"], result["height"]) == (PDF_RENDER_MAX_EDGE_PX, 49)


def test_read_image_rotates_exif_oriented_jpeg_upright(tmp_path: Path) -> None:
    path = make_image(tmp_path, (300, 200), "photo.jpg", image_format="JPEG", exif_orientation=6)
    result = read_image(path, "image/jpeg")
    assert _decode(result).size == (200, 300)
    assert (result["original_width"], result["original_height"]) == (200, 300)


def test_read_image_large_jpeg_decodes_scaled_down(tmp_path: Path) -> None:
    path = make_image(tmp_path, (6000, 4000), "photo.jpg", image_format="JPEG")
    result = read_image(path, "image/jpeg")
    assert max(result["width"], result["height"]) <= PDF_RENDER_MAX_EDGE_PX
    assert (result["original_width"], result["original_height"]) == (6000, 4000)


def test_read_image_keeps_transparency(tmp_path: Path) -> None:
    path = make_image(tmp_path, (3000, 3000), mode="RGBA", color=(0, 0, 255, 0))
    image = _decode(read_image(path, "image/png"))
    assert image.mode == "RGBA"
    assert image.getpixel((0, 0))[3] == 0


def test_read_image_photo_over_png_budget_becomes_jpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os_env_image, "PDF_PNG_MAX_BYTES", 1)
    result = read_image(make_image(tmp_path, (2000, 2000), noise=True), "image/png")
    assert result["media_type"] == "image/jpeg"
    assert _decode(result).format == "JPEG"


def test_read_image_transparent_over_png_budget_becomes_webp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os_env_image, "PDF_PNG_MAX_BYTES", 1)
    path = make_image(tmp_path, (2000, 2000), mode="RGBA", color=(0, 0, 255, 128))
    result = read_image(path, "image/png")
    assert result["media_type"] == "image/webp"
    assert _decode(result).mode == "RGBA"


def test_read_image_animated_gif_keeps_first_frame(tmp_path: Path) -> None:
    frames = [Image.new("RGB", (2000, 2000), color) for color in ((255, 0, 0), (0, 0, 255))]
    path = tmp_path / "anim.gif"
    frames[0].save(path, save_all=True, append_images=frames[1:])
    image = _decode(read_image(path, "image/gif"))
    assert getattr(image, "n_frames", 1) == 1
    red, _green, blue = image.convert("RGB").getpixel((0, 0))
    assert red > 200 and blue < 50


def test_read_image_corrupt_file_errors(tmp_path: Path) -> None:
    path = tmp_path / "broken.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\nnot really a png")
    assert str(read_image(path, "image/png")["error"]).startswith("Could not read image")


def test_read_image_mislabelled_format_errors(tmp_path: Path) -> None:
    path = make_image(tmp_path, (4, 4), "x.gif", image_format="GIF")
    assert "error" in read_image(path, "image/png")


def test_read_image_rejects_oversized_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(image_limits, "IMAGE_MAX_DECODED_PIXELS", 100)
    result = read_image(make_image(tmp_path, (20, 20)), "image/png")
    assert result["error"] == image_limits.pixel_limit_message(20, 20)


def test_read_image_refuses_oversized_png_without_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make_image(tmp_path, (20, 20))
    monkeypatch.setattr(image_limits, "IMAGE_MAX_DECODED_PIXELS", 100)
    decodes: list[object] = []
    real_load = ImageFile.ImageFile.load

    def _spy(self: ImageFile.ImageFile) -> object:
        decodes.append(self)
        return real_load(self)

    monkeypatch.setattr(ImageFile.ImageFile, "load", _spy)
    assert read_image(path, "image/png")["error"] == image_limits.pixel_limit_message(20, 20)
    assert decodes == []


def test_read_image_rejects_oversized_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os_env_image, "IMAGE_MAX_DECODED_PIXELS", 100)
    path = make_image(tmp_path, (2000, 2000), "big.jpg", image_format="JPEG")
    assert "too large to decode" in str(read_image(path, "image/jpeg")["error"])


def test_read_image_result_cap_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os_env_image, "PDF_MAX_RESULT_BYTES_PER_READ", 10)
    for size in ((40, 30), (2000, 2000)):
        result = read_image(make_image(tmp_path, size), "image/png")
        assert "result limit" in str(result["error"])
