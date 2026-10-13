"""Tests for the shared server-config loader (:mod:`omnigent.server.server_config`).

Covers path resolution (env override → ``<data_dir>/config.yaml`` →
None), loading + fail-open behavior (missing / malformed / non-mapping
→ empty dict, never a crash), and the ``config_str_list`` coercion used
for ``admins`` / ``allowed_domains``.
"""

from __future__ import annotations

import builtins
import logging
import os
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from omnigent.server import server_config as server_config_module
from omnigent.server.server_config import (
    BRANDING_ASSET_MAX_BYTES,
    BRANDING_ASSET_MAX_DECODED_PIXELS,
    BRANDING_ASSET_MAX_DIMENSION,
    BRANDING_ASSET_MAX_FRAMES,
    BRANDING_ASSETS_DIRNAME,
    automation_trigger_poll_minutes,
    branding_config,
    branding_logo_asset,
    config_str_list,
    load_branding_snapshot,
    load_picker_curation,
    load_server_config,
    resolve_config_path,
    session_title_instructions,
)


def _image_bytes(image_format: str, *, size: tuple[int, int] = (2, 2)) -> bytes:
    mode = "RGB" if image_format == "JPEG" else "RGBA"
    image = Image.new(mode, size, (25, 100, 200) if mode == "RGB" else (25, 100, 200, 255))
    output = BytesIO()
    save_kwargs: dict[str, object] = {}
    if image_format == "ICO":
        save_kwargs["sizes"] = [size]
    if image_format == "WEBP":
        save_kwargs["lossless"] = True
    image.save(output, format=image_format, **save_kwargs)
    return output.getvalue()


@pytest.mark.parametrize(
    ("setting", "expected"),
    [("", True), ("true", True), ("false", False), ('"false"', True), ("0", True)],
    ids=["default", "enabled", "disabled", "invalid-string", "invalid-number"],
)
def test_runner_tunnel_binary_setting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    expected: bool,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(f"runner_tunnel_binary_request_body: {setting}\n" if setting else "{}\n")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    assert server_config_module.runner_tunnel_binary_request_body() is expected


@pytest.mark.parametrize("enabled", [True, False], ids=["disable-live", "enable-live"])
def test_binary_kill_switch_caches_unchanged_config_and_reloads_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    enabled: bool,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(f"runner_tunnel_binary_request_body: {str(enabled).lower()}\n")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    caplog.set_level(logging.INFO, logger="omnigent.server.server_config")
    for _ in range(10):
        assert server_config_module.runner_tunnel_binary_request_body() is enabled
    loads = [record for record in caplog.records if "loaded server config" in record.message]
    assert len(loads) == 1
    old_stat = config.stat()
    config.write_text(f"runner_tunnel_binary_request_body: {str(not enabled).lower()}\n")
    os.utime(config, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
    for _ in range(10):
        assert server_config_module.runner_tunnel_binary_request_body() is not enabled
    loads = [record for record in caplog.records if "loaded server config" in record.message]
    assert len(loads) == 2
    config.unlink()
    assert server_config_module.runner_tunnel_binary_request_body() is True


def test_binary_kill_switch_retries_transient_read_failure_at_same_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("runner_tunnel_binary_request_body: false\n")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    before = config.stat()
    failed = False
    real_open = builtins.open

    def flaky_open(path, *args, **kwargs):
        nonlocal failed
        if Path(path) == config and not failed:
            failed = True
            raise OSError("transient config read failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(server_config_module, "open", flaky_open, raising=False)
    assert server_config_module.runner_tunnel_binary_request_body() is True
    assert server_config_module.runner_tunnel_binary_request_body() is False
    after = config.stat()
    assert (after.st_mtime_ns, after.st_ctime_ns, after.st_size, after.st_ino) == (
        before.st_mtime_ns,
        before.st_ctime_ns,
        before.st_size,
        before.st_ino,
    )


def _ico_bytes(entries: list[tuple[tuple[int, int], bytes]]) -> bytes:
    directory_end = 6 + len(entries) * 16
    directory = bytearray(b"\x00\x00\x01\x00" + len(entries).to_bytes(2, "little"))
    payloads = bytearray()
    for (width, height), payload in entries:
        payload_offset = directory_end + len(payloads)
        directory.extend(bytes((width if width < 256 else 0, height if height < 256 else 0, 0, 0)))
        directory.extend(b"\x00\x00\x20\x00")
        directory.extend(len(payload).to_bytes(4, "little"))
        directory.extend(payload_offset.to_bytes(4, "little"))
        payloads.extend(payload)
    return bytes(directory + payloads)


def _set_ico_entry_uint32(content: bytes, index: int, field_offset: int, value: int) -> bytes:
    modified = bytearray(content)
    start = 6 + index * 16 + field_offset
    modified[start : start + 4] = value.to_bytes(4, "little")
    return bytes(modified)


def _set_ico_entry_uint16(content: bytes, index: int, field_offset: int, value: int) -> bytes:
    modified = bytearray(content)
    start = 6 + index * 16 + field_offset
    modified[start : start + 2] = value.to_bytes(2, "little")
    return bytes(modified)


def _set_ico_entry_byte(content: bytes, index: int, field_offset: int, value: int) -> bytes:
    modified = bytearray(content)
    modified[6 + index * 16 + field_offset] = value
    return bytes(modified)


def _duplicate_ico_entry_range(content: bytes) -> bytes:
    first_size = int.from_bytes(content[14:18], "little")
    first_offset = int.from_bytes(content[18:22], "little")
    modified = _set_ico_entry_uint32(content, 1, 8, first_size)
    return _set_ico_entry_uint32(modified, 1, 12, first_offset)


def _insert_ico_payload_gap(content: bytes, gap: bytes) -> bytes:
    image_count = int.from_bytes(content[4:6], "little")
    directory_end = 6 + image_count * 16
    modified = content[:directory_end] + gap + content[directory_end:]
    for index in range(image_count):
        offset_start = 6 + index * 16 + 12
        payload_offset = int.from_bytes(modified[offset_start : offset_start + 4], "little")
        modified = _set_ico_entry_uint32(modified, index, 12, payload_offset + len(gap))
    return modified


def _dib_ico_bytes(*, size: tuple[int, int] = (16, 16)) -> bytes:
    image = Image.new("RGBA", size, (25, 100, 200, 255))
    output = BytesIO()
    image.save(output, format="ICO", sizes=[size], bitmap_format="bmp")
    return output.getvalue()


_VALID_RASTERS = {
    "logo.gif": (_image_bytes("GIF"), "image/gif"),
    "logo.ico": (_image_bytes("ICO", size=(16, 16)), "image/x-icon"),
    "logo.jpeg": (_image_bytes("JPEG"), "image/jpeg"),
    "logo.jpg": (_image_bytes("JPEG"), "image/jpeg"),
    "logo.png": (_image_bytes("PNG"), "image/png"),
    "logo.webp": (_image_bytes("WEBP"), "image/webp"),
}
_PNG = _VALID_RASTERS["logo.png"][0]


def _pin_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point <data_dir> at tmp_path and clear the explicit-path override."""
    monkeypatch.delenv("OMNIGENT_CONFIG", raising=False)
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))


# ── path resolution ───────────────────────────────────────────────


def test_resolve_config_path_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``OMNIGENT_CONFIG`` wins over the data-dir default."""
    p = tmp_path / "custom.yaml"
    p.write_text("{}")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(p))
    assert resolve_config_path() == p


def test_resolve_config_path_default_when_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Falls back to ``<data_dir>/config.yaml`` when that file exists."""
    _pin_data_dir(monkeypatch, tmp_path)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("admins: [a@x.com]\n")
    assert resolve_config_path() == cfg


def test_resolve_config_path_none_when_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No env, no default file → ``None`` (pure-env back-compat)."""
    _pin_data_dir(monkeypatch, tmp_path)
    assert resolve_config_path() is None


# ── loading ───────────────────────────────────────────────────────


def test_load_server_config_parses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A well-formed config loads into a dict."""
    _pin_data_dir(monkeypatch, tmp_path)
    (tmp_path / "config.yaml").write_text("admins:\n  - a@x.com\nallowed_domains: [x.com]\n")
    cfg = load_server_config()
    assert cfg["admins"] == ["a@x.com"]
    assert cfg["allowed_domains"] == ["x.com"]


def test_load_server_config_empty_when_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No config file → empty dict (not an error)."""
    _pin_data_dir(monkeypatch, tmp_path)
    assert load_server_config() == {}


def test_load_server_config_malformed_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Malformed YAML fails open to empty rather than crashing startup."""
    _pin_data_dir(monkeypatch, tmp_path)
    (tmp_path / "config.yaml").write_text("admins: [unclosed\n")
    assert load_server_config() == {}


def test_load_server_config_non_mapping_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A top-level non-mapping (e.g. a list) is ignored."""
    _pin_data_dir(monkeypatch, tmp_path)
    (tmp_path / "config.yaml").write_text("- a\n- b\n")
    assert load_server_config() == {}


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record each YAML parse the loader runs; return the list of parsed streams."""
    parses: list[object] = []
    parse = server_config_module.yaml.safe_load

    def _counted(stream: object) -> object:
        parses.append(stream)
        return parse(stream)

    monkeypatch.setattr(server_config_module.yaml, "safe_load", _counted)
    return parses


def test_load_server_config_parses_an_unchanged_file_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An unchanged file is parsed and logged once, and each caller gets its own copy."""
    _pin_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(server_config_module, "_CONFIG_SETTLE_NS", 0)
    (tmp_path / "config.yaml").write_text("admins: [a@example.com]\nsandbox: {ttl: 5}\n")
    parses = _count_parses(monkeypatch)

    with caplog.at_level(logging.INFO, logger=server_config_module.logger.name):
        first = load_server_config()
        first["admins"].append("mutated@example.com")
        first["sandbox"]["ttl"] = 99
        second = load_server_config()
        third = load_server_config()

    assert len(parses) == 1
    assert second == third == {"admins": ["a@example.com"], "sandbox": {"ttl": 5}}
    assert second is not third
    assert second["admins"] is not third["admins"]
    # Only the real read logs "loaded server config".
    loaded = [r for r in caplog.records if r.getMessage().startswith("loaded server config")]
    assert len(loaded) == 1


def test_load_server_config_rereads_the_file_after_an_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An edit applies on the next call, even one that keeps the file's size."""
    _pin_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(server_config_module, "_CONFIG_SETTLE_NS", 0)
    config = tmp_path / "config.yaml"
    config.write_text("copy_max_files: 3\n")
    parses = _count_parses(monkeypatch)
    assert load_server_config() == {"copy_max_files": 3}
    # Backdate the edit: a settled timestamp that differs from the cached one.
    edited_at = config.stat().st_mtime_ns - 10_000_000_000

    config.write_text("copy_max_files: 1\n")
    os.utime(config, ns=(edited_at, edited_at))

    assert load_server_config() == {"copy_max_files": 1}
    assert load_server_config() == {"copy_max_files": 1}
    assert len(parses) == 2


def test_load_server_config_rereads_a_file_changed_moments_ago(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file written within the settle window isn't cached yet.

    Its timestamps may not change on a second write in the same clock tick,
    so caching it could hide that write.
    """
    _pin_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(server_config_module, "_CONFIG_SETTLE_NS", 3_600 * 1_000_000_000)
    (tmp_path / "config.yaml").write_text("copy_max_files: 3\n")
    parses = _count_parses(monkeypatch)

    assert load_server_config() == {"copy_max_files": 3}
    assert load_server_config() == {"copy_max_files": 3}
    assert len(parses) == 2


def test_load_server_config_does_not_cache_a_recent_file_that_parses_slowly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file unsettled when read stays uncached even if its parse outlasts the window.

    Here a same-size edit lands in the same timestamp tick, so the file's
    metadata doesn't change, while the first parse runs past the settle window.
    The next call must still see the edit.
    """
    _pin_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(server_config_module, "_CONFIG_SETTLE_NS", 1_000_000_000)
    config = tmp_path / "config.yaml"
    config.write_text("copy_max_files: 3\n")
    frozen = config.stat()
    written_at_ns = max(frozen.st_mtime_ns, frozen.st_ctime_ns)
    clock = {"now": written_at_ns + 100_000_000}
    monkeypatch.setattr(
        server_config_module, "time", SimpleNamespace(time_ns=lambda: clock["now"])
    )
    # Identical metadata for both reads: the edit can't change the file's identity.
    real_stat = os.stat
    monkeypatch.setattr(
        server_config_module.os,
        "stat",
        lambda path, *args, **kwargs: (
            frozen if Path(path) == config else real_stat(path, *args, **kwargs)
        ),
    )
    parse = server_config_module.yaml.safe_load

    def _slow_parse(stream: object) -> object:
        clock["now"] += 2_000_000_000
        return parse(stream)

    monkeypatch.setattr(server_config_module.yaml, "safe_load", _slow_parse)

    assert load_server_config() == {"copy_max_files": 3}
    config.write_text("copy_max_files: 1\n")
    assert load_server_config() == {"copy_max_files": 1}


# ── config_str_list ───────────────────────────────────────────────


def test_config_str_list_accepts_list() -> None:
    assert config_str_list(["a@x.com", "b@x.com"]) == ["a@x.com", "b@x.com"]


def test_config_str_list_accepts_scalar() -> None:
    """A single scalar is wrapped — a one-entry value needn't be a list."""
    assert config_str_list("a@x.com") == ["a@x.com"]


def test_config_str_list_none_is_empty() -> None:
    assert config_str_list(None) == []


def test_config_str_list_strips_and_drops_empty() -> None:
    assert config_str_list(["  a@x.com  ", "", "  "]) == ["a@x.com"]


@pytest.mark.parametrize("value", [10, 30, 60, 240])
def test_automation_trigger_poll_minutes(value: int) -> None:
    assert automation_trigger_poll_minutes({}) == 10
    assert automation_trigger_poll_minutes({"automation_trigger_poll_minutes": value}) == value


@pytest.mark.parametrize("value", [9, 241, 10.5, True, "30", None])
def test_automation_trigger_poll_minutes_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError, match="integer from 10 to 240"):
        automation_trigger_poll_minutes({"automation_trigger_poll_minutes": value})


def test_session_title_instructions_accepts_trimmed_string() -> None:
    assert (
        session_title_instructions(
            {"session_title_instructions": "  Prefix titles with the current date.  "}
        )
        == "Prefix titles with the current date."
    )


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", ["not", "a", "string"], "x" * 4_001],
)
def test_session_title_instructions_ignores_unset_or_invalid_values(value: object) -> None:
    assert session_title_instructions({"session_title_instructions": value}) is None


def _write_branding_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, logo: str) -> Path:
    config = tmp_path / "config.yaml"
    config.write_text(f"branding:\n  logo:\n    main: {logo}\n")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    assets = tmp_path / BRANDING_ASSETS_DIRNAME
    assets.mkdir()
    return assets


@pytest.mark.parametrize(
    ("filename", "content", "media_type"),
    [
        pytest.param(filename, *fixture, id=filename)
        for filename, fixture in _VALID_RASTERS.items()
    ],
)
def test_branding_logo_accepts_fully_decoded_rasters_in_assets_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    filename: str,
    content: bytes,
    media_type: str,
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, filename)
    logo = assets / filename
    logo.write_bytes(content)

    asset = branding_logo_asset()

    assert asset is not None
    assert asset.path == logo
    assert asset.media_type == media_type
    assert asset.content == content
    assert branding_config()["logos"]["main"] == "/v1/branding/logo/main"


def test_branding_snapshot_validates_shared_logo_file_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "branding:\n  logo:\n    main: logo.png\n    loading: ./logo.png\n    favicon: logo.png\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    assets = tmp_path / BRANDING_ASSETS_DIRNAME
    assets.mkdir()
    logo = assets / "logo.png"
    logo.write_bytes(_PNG)

    validated_paths: list[Path] = []
    original = server_config_module._validated_image

    def _counted_validation(path: Path) -> server_config_module.BrandingAsset | None:
        validated_paths.append(path)
        return original(path)

    monkeypatch.setattr(server_config_module, "_validated_image", _counted_validation)

    snapshot = load_branding_snapshot()

    assert validated_paths == [logo.resolve()]
    assert snapshot.logo_asset("main") is snapshot.logo_asset("loading")
    assert snapshot.logo_asset("main") is snapshot.logo_asset("favicon")
    assert snapshot.config()["logos"] == {
        "main": "/v1/branding/logo/main",
        "loading": "/v1/branding/logo/loading",
        "favicon": "/v1/branding/logo/favicon",
    }


def test_branding_logo_accepts_every_ico_directory_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    content = _ico_bytes(
        [
            ((16, 16), _image_bytes("PNG", size=(16, 16))),
            ((32, 32), _image_bytes("PNG", size=(32, 32))),
        ]
    )
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(content)

    asset = branding_logo_asset()

    assert asset is not None
    assert asset.content == content


def test_branding_logo_rejects_corrupt_secondary_ico_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    content = _ico_bytes(
        [
            ((16, 16), _image_bytes("PNG", size=(16, 16))),
            ((32, 32), b"\x89PNG\r\n\x1a\nAPI_TOKEN=top-secret"),
        ]
    )
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(content)

    assert branding_logo_asset() is None


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(
            lambda content: _set_ico_entry_uint32(content, 0, 8, 0),
            id="zero-size",
        ),
        pytest.param(
            lambda content: _set_ico_entry_uint32(content, 0, 12, 6),
            id="offset-in-directory",
        ),
        pytest.param(
            lambda content: _set_ico_entry_uint32(content, 1, 12, len(content) - 1),
            id="out-of-bounds",
        ),
        pytest.param(
            _duplicate_ico_entry_range,
            id="duplicate-range",
        ),
        pytest.param(
            lambda content: _set_ico_entry_uint32(
                content,
                0,
                8,
                int.from_bytes(content[14:18], "little") + 1,
            ),
            id="overlap",
        ),
        pytest.param(lambda content: content[:-1], id="truncated"),
        pytest.param(
            lambda content: _insert_ico_payload_gap(content, b"API_TOKEN=top-secret"),
            id="hidden-gap",
        ),
    ],
)
def test_branding_logo_rejects_invalid_ico_entry_ranges(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mutate: Callable[[bytes], bytes],
) -> None:
    content = _ico_bytes(
        [
            ((16, 16), _image_bytes("PNG", size=(16, 16))),
            ((32, 32), _image_bytes("PNG", size=(32, 32))),
        ]
    )
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(mutate(content))

    assert branding_logo_asset() is None


def test_branding_logo_rejects_hidden_bytes_inside_ico_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _image_bytes("PNG", size=(16, 16)) + b"API_TOKEN=top-secret"
    content = _ico_bytes([((16, 16), payload)])
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(content)

    assert branding_logo_asset() is None


def test_branding_logo_rejects_ico_metadata_dimension_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    content = _ico_bytes([((32, 32), _image_bytes("PNG", size=(16, 16)))])
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(content)

    assert branding_logo_asset() is None


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda content: _set_ico_entry_byte(content, 0, 2, 1), id="color-count"),
        pytest.param(lambda content: _set_ico_entry_byte(content, 0, 3, 1), id="reserved"),
        pytest.param(lambda content: _set_ico_entry_uint16(content, 0, 4, 2), id="planes"),
        pytest.param(lambda content: _set_ico_entry_uint16(content, 0, 6, 7), id="bit-count"),
    ],
)
def test_branding_logo_rejects_invalid_ico_directory_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mutate: Callable[[bytes], bytes],
) -> None:
    content = _ico_bytes([((16, 16), _image_bytes("PNG", size=(16, 16)))])
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(mutate(content))

    assert branding_logo_asset() is None


def test_branding_logo_rejects_unsupported_ico_embedded_encoding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(_dib_ico_bytes())

    assert branding_logo_asset() is None


def test_branding_logo_rejects_excessive_ico_entry_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _image_bytes("PNG", size=(1, 1))
    content = _ico_bytes([((1, 1), payload)] * (BRANDING_ASSET_MAX_FRAMES + 1))
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(content)

    assert branding_logo_asset() is None


def test_branding_logo_rejects_excessive_ico_aggregate_pixels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    size = (16, 16)
    payload = _image_bytes("PNG", size=size)
    content = _ico_bytes([(size, payload), (size, payload)])
    monkeypatch.setattr(
        server_config_module,
        "BRANDING_ASSET_MAX_DECODED_PIXELS",
        size[0] * size[1] * 2 - 1,
    )
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.ico")
    (assets / "logo.ico").write_bytes(content)

    assert size[0] * size[1] * 2 < BRANDING_ASSET_MAX_DECODED_PIXELS
    assert branding_logo_asset() is None


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("secret.txt", b"api_key: super-secret"),
        ("secret.png", b"api_key: super-secret"),
        ("passive.svg", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
        ("active.svg", b"<svg><script>alert(1)</script></svg>"),
        ("event.svg", b'<svg onload="alert(1)"></svg>'),
        ("external.svg", b'<svg><image href="https://example.com/x"/></svg>'),
        ("css.svg", b"<svg><style>@import url(https://example.com/x)</style></svg>"),
    ],
)
def test_branding_logo_rejects_non_images_and_all_svg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, content: bytes
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, filename)
    (assets / filename).write_bytes(content)

    assert branding_logo_asset() is None
    assert branding_config()["logos"]["main"] is None


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        pytest.param("secret.png", b"\x89PNG\r\n\x1a\nAPI_TOKEN=top-secret", id="png"),
        pytest.param("secret.jpg", b"\xff\xd8\xffAPI_TOKEN=top-secret\xff\xd9", id="jpeg"),
        pytest.param("secret.gif", b"GIF89aAPI_TOKEN=top-secret;", id="gif"),
        pytest.param("secret.webp", b"RIFF\x14\x00\x00\x00WEBPAPI_TOKEN=top-secret", id="webp"),
        pytest.param("secret.ico", b"\x00\x00\x01\x00API_TOKEN=top-secret", id="ico"),
    ],
)
def test_branding_logo_rejects_magic_prefixed_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, content: bytes
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, filename)
    (assets / filename).write_bytes(content)

    assert branding_logo_asset() is None


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        pytest.param(
            filename,
            fixture[0][: max(1, len(fixture[0]) // 2)],
            id=filename,
        )
        for filename, fixture in _VALID_RASTERS.items()
    ],
)
def test_branding_logo_rejects_truncated_rasters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, content: bytes
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, filename)
    (assets / filename).write_bytes(content)

    assert branding_logo_asset() is None


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        pytest.param(filename, fixture[0] + b"API_TOKEN=top-secret", id=filename)
        for filename, fixture in _VALID_RASTERS.items()
    ],
)
def test_branding_logo_rejects_trailing_payloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, content: bytes
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, filename)
    (assets / filename).write_bytes(content)

    assert branding_logo_asset() is None


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        pytest.param(
            "logo.jpg",
            _VALID_RASTERS["logo.jpg"][0] + b"API_TOKEN=top-secret\xff\xd9",
            id="jpeg-fake-final-eoi",
        ),
        pytest.param(
            "logo.gif",
            _VALID_RASTERS["logo.gif"][0] + b"API_TOKEN=top-secret;",
            id="gif-fake-final-trailer",
        ),
    ],
)
def test_branding_logo_rejects_payloads_hidden_before_fake_terminators(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, content: bytes
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, filename)
    (assets / filename).write_bytes(content)

    assert branding_logo_asset() is None


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"x" * (BRANDING_ASSET_MAX_BYTES + 1), id="oversized"),
    ],
)
def test_branding_logo_rejects_empty_and_oversized_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: bytes
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.png")
    (assets / "logo.png").write_bytes(content)

    assert branding_logo_asset() is None


def test_branding_logo_rejects_excessive_dimensions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.png")
    (assets / "logo.png").write_bytes(
        _image_bytes("PNG", size=(BRANDING_ASSET_MAX_DIMENSION + 1, 1))
    )

    assert branding_logo_asset() is None


def test_branding_logo_cannot_serve_config_directory_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_branding_config(monkeypatch, tmp_path, "secrets.png")
    (tmp_path / "secrets.png").write_bytes(_PNG)

    assert branding_logo_asset() is None


@pytest.mark.parametrize("logo", ["../secret.png", "/tmp/secret.png"])
def test_branding_logo_rejects_escape_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, logo: str
) -> None:
    _write_branding_config(monkeypatch, tmp_path, logo)
    assert branding_logo_asset() is None


def test_branding_logo_rejects_file_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assets = _write_branding_config(monkeypatch, tmp_path, "logo.png")
    secret = tmp_path / "secret.png"
    secret.write_bytes(_PNG)
    (assets / "logo.png").symlink_to(secret)

    assert branding_logo_asset() is None


def test_branding_logo_rejects_symlinked_assets_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("branding:\n  logo: logo.png\n")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    external = tmp_path / "external"
    external.mkdir()
    (external / "logo.png").write_bytes(_PNG)
    (tmp_path / BRANDING_ASSETS_DIRNAME).symlink_to(external, target_is_directory=True)

    assert branding_logo_asset() is None


_DEFAULT_EXTENSIONS = {
    ".zip",
    ".docx",
    ".xlsx",
    ".pptx",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".mp4",
    ".mov",
    ".webm",
}


@pytest.mark.parametrize(
    ("raw", "extensions", "all_types"),
    [
        (None, _DEFAULT_EXTENSIONS, False),
        ("*", _DEFAULT_EXTENSIONS, True),
        # A list-valued setting can express "all types" the same way.
        (["*"], _DEFAULT_EXTENSIONS, True),
        (["*", "log"], _DEFAULT_EXTENSIONS | {".log"}, True),
        # A list replaces the defaults.
        ([".gz", "HAR"], {".gz", ".har"}, False),
        ([], set(), False),
        # A malformed entry is skipped; nothing usable keeps the defaults.
        ([42, ".gz"], {".gz"}, False),
        ([42], _DEFAULT_EXTENSIONS, False),
        ({"gz": True}, _DEFAULT_EXTENSIONS, False),
        # Files match on their last extension, so a compound entry can never match.
        ([".tar.gz", ".har"], {".har"}, False),
        ([".tar.gz"], _DEFAULT_EXTENSIONS, False),
    ],
)
def test_parse_filesystem_attachment_policy(
    raw: object, extensions: set[str], all_types: bool
) -> None:
    """Configured values map to the extensions delivered as files and the fallback rule."""
    from omnigent.server.server_config import parse_filesystem_attachment_policy

    policy = parse_filesystem_attachment_policy(raw)

    assert set(policy.extensions) == extensions
    assert policy.all_types is all_types


def test_filesystem_attachment_policy_reads_the_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The setting comes from the server config file."""
    from omnigent.server.server_config import filesystem_attachment_policy

    config = tmp_path / "config.yaml"
    config.write_text('filesystem_attachment_allowed_extensions: "*"\n')
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))

    assert filesystem_attachment_policy().all_types


# ── New Chat picker curation ──────────────────────────────────────


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"restrict_to_agent_names": []},
        {"restrict_to_agent_names": [""]},
        # An operator clearing a key in place means "no curation", not "nothing".
        {"restrict_to_agent_names": "  ", "default_agent_name": "  "},
    ],
    ids=["absent", "empty-list", "blank-name", "blank-values"],
)
def test_picker_curation_is_empty_without_config(config: dict[str, object]) -> None:
    """Absent, empty or blank keys mean the full roster, which is every existing deployment."""
    curation = load_picker_curation(config)

    assert curation.restrict_to_agent_names == ()
    assert curation.default_agent_name is None
    assert curation.restricted is False
    assert curation.config() == {"restrict_to_agent_names": [], "default_agent_name": None}


def test_picker_curation_keeps_the_configured_order_and_drops_repeats() -> None:
    """The order is the operator's: a deployment can put its own agent first."""
    curation = load_picker_curation(
        {"restrict_to_agent_names": ["polly", "debby", "polly"], "default_agent_name": "debby"}
    )

    assert curation.restrict_to_agent_names == ("polly", "debby")
    assert curation.default_agent_name == "debby"
    assert curation.restricted is True


def test_picker_curation_accepts_a_single_name_without_a_list() -> None:
    """One agent is the common case; requiring YAML list syntax for it is a trap."""
    curation = load_picker_curation({"restrict_to_agent_names": "polly"})

    assert curation.restrict_to_agent_names == ("polly",)


@pytest.mark.parametrize("value", [42, {"polly": True}, True, [42], ["polly", 42]])
def test_picker_restriction_of_the_wrong_type_is_ignored(
    value: object, caplog: pytest.LogCaptureFixture
) -> None:
    """Fail open: a malformed value must not empty a deployment's picker."""
    with caplog.at_level(logging.WARNING, logger="omnigent.server.server_config"):
        curation = load_picker_curation({"restrict_to_agent_names": value})

    assert curation.restrict_to_agent_names == ()
    assert "restrict_to_agent_names" in caplog.text


def test_picker_default_of_the_wrong_type_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    """Same for the default: ignore it rather than pre-selecting nonsense."""
    with caplog.at_level(logging.WARNING, logger="omnigent.server.server_config"):
        curation = load_picker_curation({"default_agent_name": ["polly"]})

    assert curation.default_agent_name is None
    assert "default_agent_name" in caplog.text


def test_a_default_outside_the_restriction_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    """It could never be selected, so keeping it would pin a pick that cannot exist."""
    with caplog.at_level(logging.WARNING, logger="omnigent.server.server_config"):
        curation = load_picker_curation(
            {"restrict_to_agent_names": ["polly"], "default_agent_name": "debby"}
        )

    assert curation.restrict_to_agent_names == ("polly",)
    assert curation.default_agent_name is None
    assert "does not offer" in caplog.text


def test_a_default_without_any_restriction_is_kept() -> None:
    """Pre-selecting an agent does not imply hiding the others."""
    curation = load_picker_curation({"default_agent_name": "polly"})

    assert curation.restrict_to_agent_names == ()
    assert curation.default_agent_name == "polly"


@pytest.mark.parametrize(
    "name,default",
    [
        ("max_file_bytes", 1024**3),
        ("chunk_initial_bytes", 1024**2),
        ("chunk_max_bytes", 8 * 1024**2),
        ("max_files_per_batch", 100),
        ("max_batch_bytes", 5 * 1024**3),
        ("max_open_per_session", 16),
        ("max_open_bytes_per_session", 5 * 1024**3),
        ("parallel_files", 2),
        ("chunk_timeout_s", 60),
        ("finalize_timeout_s", 120),
        ("staging_idle_ttl_s", 3600),
        ("staging_max_age_s", 86400),
    ],
)
def test_workspace_upload_settings(tmp_path, monkeypatch, name, default):
    config = tmp_path / "upload.yaml"
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    key = "workspace_upload_" + name
    setting = getattr(server_config_module, key)
    config.write_text("{}\n")
    assert setting() == default
    config.write_text(f"{key}: 0\n")
    assert setting() == default
    config.write_text(f"{key}: invalid\n")
    assert setting() == default
    config.write_text(f"{key}: 7\n")
    assert setting() == (256 * 1024 if name == "chunk_max_bytes" else 7)
    if name == "chunk_max_bytes":
        config.write_text(f"{key}: {64 * 1024**2}\n")
        assert setting() == 16 * 1024**2
