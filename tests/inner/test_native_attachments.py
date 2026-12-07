"""Tests for the shared native-executor attachment helpers."""

from __future__ import annotations

import base64
import hashlib
import importlib
import logging
import os
import re
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.inner.native_attachments import (
    ATTACHMENT_MARKER_STRIP_PATTERN,
    CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
    CAP_FILESYSTEM_ATTACHMENTS,
    UNRESOLVED_ATTACHMENT_MARKER_PATTERN,
    DataUri,
    attachment_cache_dir,
    attachment_reference_line,
    codex_resize_metadata_path,
    decode_data_uri,
    filesystem_attachment_capability,
    has_unresolved_file_id,
    inline_filesystem_attachment_name,
    materialize_attachment,
    materialize_workspace_attachment,
    parse_data_uri,
    reference_inline_images,
    requires_filesystem,
    resize_notice,
    resolve_file_id_block,
    unresolved_attachment_marker,
    uses_filesystem_delivery,
    workspace_attachment_reference_line,
)
from omnigent.native.image_content import IMAGE_REFERENCE_HEADER, image_file_id

# A 1x1 transparent PNG, base64-encoded — small but a real decodable image.
_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
)
_PNG_DATA_URI = f"data:image/png;base64,{_PNG_B64}"


def test_resize_alias_copy_failure_leaves_no_partial_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "photo.png"
    path.write_bytes(base64.b64decode(_PNG_B64))
    dimensions = {"width": 6000, "height": 4000}

    def fail_copy(source: Path, destination: Path) -> None:
        destination.write_bytes(source.read_bytes()[:8])
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("omnigent.inner.native_attachments.shutil.copyfile", fail_copy)
        assert codex_resize_metadata_path(path, dimensions) == path
    assert list(tmp_path.iterdir()) == [path]
    alias = codex_resize_metadata_path(path, dimensions)
    assert alias != path
    assert alias.read_bytes() == path.read_bytes()
    assert codex_resize_metadata_path(path, dimensions) == alias


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [False, True])
async def test_inline_images_use_session_file_references(stored: bool) -> None:
    image_bytes = base64.b64decode(_PNG_B64)
    file_id = image_file_id("session/one", image_bytes)
    content = [
        {"type": "input_text", "text": "before"},
        {"type": "input_image", "image_url": _PNG_DATA_URI},
        {"type": "input_text", "text": "after"},
    ]
    requests: list[httpx.Request] = []
    available = stored

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal available
        requests.append(request)
        resource = {"id": file_id, "name": "stored.png"}
        assert request.method == "POST"
        if request.url.path.endswith("/reference"):
            assert str(request.url).endswith(f"/session%2Fone/resources/files/{file_id}/reference")
            return httpx.Response(200, json=resource) if available else httpx.Response(404)
        assert request.headers[IMAGE_REFERENCE_HEADER] == "1"
        assert image_bytes in request.content
        available = True
        return httpx.Response(201, json=resource)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        referenced = await reference_inline_images(
            client, session_id="session/one", content=content
        )

    assert referenced == [
        content[0],
        {"type": "input_image", "file_id": file_id, "filename": "stored.png"},
        content[2],
    ]
    assert content[1]["image_url"] == _PNG_DATA_URI
    assert [request.url.path.endswith("/reference") for request in requests] == (
        [True] if stored else [True, False, True]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "image_url", ["data:image/png;base64,???", "https://example.test/image.png", None]
)
async def test_unusable_inline_images_keep_their_existing_representation(
    image_url: object,
) -> None:
    content = [{"type": "input_image", "image_url": image_url}]

    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected attachment request: {request.method}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        assert (
            await reference_inline_images(client, session_id="session", content=content) == content
        )


@pytest.mark.parametrize("filename", ["screen's hot.png", "../../.bashrc", None])
def test_terminal_image_cache_uses_a_native_image_filename(filename: str | None) -> None:
    from omnigent.inner.native_attachments import (
        cache_terminal_attachment,
        terminal_attachment_cache_dir,
    )

    block = {"type": "input_image", "image_url": _PNG_DATA_URI, "filename": filename}
    path = cache_terminal_attachment(block, "native-image-cache")
    assert path is not None
    assert path.parent == terminal_attachment_cache_dir("native-image-cache")
    assert path.name == "image.png"
    assert path.read_bytes() == base64.b64decode(_PNG_B64)
    assert block["filename"] == filename


def test_parse_data_uri_splits_mime_and_payload() -> None:
    """
    parse_data_uri returns the MIME type and base64 payload separately.

    Proves the header is stripped of both the ``data:`` prefix and the
    ``;base64`` suffix so callers get a clean MIME type. A failure here
    means downstream extension/MIME logic would key off a malformed
    string and pick the wrong file extension.
    """
    parsed = parse_data_uri(_PNG_DATA_URI)

    assert parsed == DataUri(mime_type="image/png", base64_payload=_PNG_B64)


def test_parse_data_uri_without_comma_raises() -> None:
    """
    parse_data_uri rejects a URI that has no comma separator.

    A failure (no raise) would mean a malformed URI silently yields an
    empty payload and a later base64 decode produces empty bytes
    instead of surfacing the bad input.
    """
    with pytest.raises(ValueError, match="no comma separator"):
        parse_data_uri("data:image/png;base64")


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        (_PNG_DATA_URI, (base64.b64decode(_PNG_B64), "image/png")),
        # No payload after the comma.
        ("data:image/png;base64,", None),
        # Not valid base64.
        ("data:image/png;base64,A", None),
        ("data:image/png;base64", None),
    ],
)
def test_decode_data_uri_returns_bytes_or_none(
    uri: str, expected: tuple[bytes, str] | None
) -> None:
    """decode_data_uri decodes a usable payload and reports an unusable one as None."""
    assert decode_data_uri(uri) == expected


def test_materialize_attachment_writes_decoded_bytes(tmp_path: Path) -> None:
    """
    An image block is decoded and written into the session cache.

    Proves the bytes written are the decoded PNG (not the base64 text),
    so a Codex ``localImage`` path or a Claude ``[Attached: ...]``
    reference points at a real, openable image. A failure means the
    attachment never reached disk and the model would see nothing.
    """
    block = {"type": "input_image", "image_url": _PNG_DATA_URI}

    path = materialize_attachment(block, tmp_path)

    assert path is not None
    assert path.parent == attachment_cache_dir(tmp_path)
    assert path.read_bytes() == base64.b64decode(_PNG_B64)
    assert path.suffix == ".png"  # MIME-derived extension when no filename given


def test_materialize_attachment_uses_block_filename(tmp_path: Path) -> None:
    """
    A supplied filename is honored (basename only, to avoid traversal).

    Proves a caller-provided ``filename`` is used for the on-disk name
    but stripped to its basename. A failure here would either lose the
    user's filename or, worse, let ``../`` components escape the
    cache directory.
    """
    block = {
        "type": "input_image",
        "image_url": _PNG_DATA_URI,
        "filename": "../../evil.png",
    }

    path = materialize_attachment(block, tmp_path)

    assert path is not None
    assert path.name == "evil.png"
    assert path.parent == attachment_cache_dir(tmp_path)


def test_materialize_attachment_ignores_non_string_filename(tmp_path: Path) -> None:
    block = {
        "type": "input_image",
        "image_url": _PNG_DATA_URI,
        "filename": 42,
    }

    path = materialize_attachment(block, tmp_path)

    assert path is not None
    assert path.name.startswith("attachment_")
    assert path.suffix == ".png"


def test_materialize_attachment_returns_none_without_data_uri(tmp_path: Path) -> None:
    """
    A block whose data URI is missing yields ``None`` and writes nothing.

    Proves an unresolved attachment (e.g. a bare ``file_id`` the content
    resolver never filled in) is skipped rather than crashing. A failure
    would surface as an exception mid-turn or an empty file on disk.
    """
    block = {"type": "input_image", "file_id": "file_unresolved"}

    path = materialize_attachment(block, tmp_path)

    assert path is None
    assert not (attachment_cache_dir(tmp_path)).exists()


def test_materialize_attachment_unresolved_file_id_logs_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """
    An unresolved ``file_id`` block is logged at ERROR, not WARNING.

    The block reaching an executor unresolved means the attachment is
    about to be lost for the whole turn; a warning was too quiet for a
    failure whose user-visible symptom is a hallucinated attachment.
    """
    block = {"type": "input_image", "file_id": "file_unresolved"}

    with caplog.at_level(logging.ERROR, logger="omnigent.inner.native_attachments"):
        path = materialize_attachment(block, tmp_path)

    assert path is None
    records = [
        record
        for record in caplog.records
        if "unresolved file_id file_unresolved" in record.getMessage()
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR


def test_unresolved_attachment_marker_names_the_attachment() -> None:
    """
    The marker names the attachment by filename, falling back to file_id.

    Proves the placeholder callers emit for a failed attachment tells
    the model (and the user, via the mirrored transcript) WHICH file was
    lost, instead of the attachment silently vanishing.
    """
    named = {"type": "input_image", "file_id": "file_x", "filename": "photo.png"}
    unnamed = {"type": "input_image", "file_id": "file_x"}
    bare = {"type": "input_image"}

    assert unresolved_attachment_marker(named) == "[Attachment photo.png could not be loaded]"
    assert unresolved_attachment_marker(unnamed) == "[Attachment file_x could not be loaded]"
    assert unresolved_attachment_marker(bare) == "[Attachment attachment could not be loaded]"


def test_unresolved_attachment_marker_sanitizes_bracketed_names() -> None:
    """
    Brackets and newlines in the filename cannot break the marker shape.

    Consumers (title synthesis, TUI forwarders) match the marker via
    UNRESOLVED_ATTACHMENT_MARKER_PATTERN; an unsanitized ``]`` in the
    name would end their match early and leak marker fragments into
    titles and mirrored chat bubbles.
    """
    bracketed = unresolved_attachment_marker(
        {"type": "input_image", "filename": "shot [final].png"}
    )
    multiline = unresolved_attachment_marker({"type": "input_image", "filename": "a\nb.png"})

    assert bracketed == "[Attachment shot _final_.png could not be loaded]"
    assert re.fullmatch(UNRESOLVED_ATTACHMENT_MARKER_PATTERN, bracketed)
    assert re.fullmatch(UNRESOLVED_ATTACHMENT_MARKER_PATTERN, multiline)


def test_materialize_attachment_reuses_identical_existing_file(tmp_path: Path) -> None:
    """
    Re-materializing identical bytes returns the existing file.

    History replays re-materialize the same blocks on every resume;
    without content-equal dedupe the cache would grow a suffixed
    copy per resume. Different bytes under the same name still get a
    fresh suffixed path.
    """
    block = {"type": "input_image", "image_url": _PNG_DATA_URI, "filename": "photo.png"}
    other_payload = base64.b64encode(b"other-bytes").decode()
    other = {
        "type": "input_image",
        "image_url": f"data:image/png;base64,{other_payload}",
        "filename": "photo.png",
    }

    first = materialize_attachment(block, tmp_path)
    second = materialize_attachment(block, tmp_path)
    third = materialize_attachment(other, tmp_path)

    assert first is not None
    assert second == first
    assert third is not None and third != first
    assert len(list((attachment_cache_dir(tmp_path)).iterdir())) == 2


def test_materialize_attachment_same_name_collision_is_bounded(tmp_path: Path) -> None:
    """
    Same-named attachments with different bytes stay bounded across rebuilds.

    A transcript that carries two distinct ``image.png`` uploads is
    re-materialized on every runner restart. A randomized collision path
    would hand the second attachment a fresh name each rebuild and grow
    the cache without bound; the collision path must be derived from
    the content so each distinct payload keeps exactly one file.
    """
    first_payload = base64.b64encode(b"first-image-bytes").decode()
    second_payload = base64.b64encode(b"second-image-bytes").decode()
    first_block = {
        "type": "input_image",
        "image_url": f"data:image/png;base64,{first_payload}",
        "filename": "image.png",
    }
    second_block = {
        "type": "input_image",
        "image_url": f"data:image/png;base64,{second_payload}",
        "filename": "image.png",
    }

    rebuilds = [
        (
            materialize_attachment(first_block, tmp_path),
            materialize_attachment(second_block, tmp_path),
        )
        for _ in range(4)
    ]

    uploads = attachment_cache_dir(tmp_path)
    assert len(list(uploads.iterdir())) == 2
    # Every rebuild resolves to the same pair of paths.
    assert all(pair == rebuilds[0] for pair in rebuilds)
    assert rebuilds[0][0] != rebuilds[0][1]
    assert rebuilds[0][0].read_bytes() == base64.b64decode(first_payload)
    assert rebuilds[0][1].read_bytes() == base64.b64decode(second_payload)


def test_materialize_attachment_sanitizes_bracketed_filenames(tmp_path: Path) -> None:
    """
    Brackets in the filename cannot break the "[Attached: ...]" line.

    The success-path reference line is matched by the same consumers as
    the unresolved marker; an unsanitized ``]`` in the written path
    would end their ``\\[Attached:[^\\]]*\\]`` match early.
    """
    block = {
        "type": "input_image",
        "image_url": _PNG_DATA_URI,
        "filename": "shot [final].png",
    }

    path = materialize_attachment(block, tmp_path)

    assert path is not None
    assert path.name == "shot _final_.png"


def test_attachment_reference_line_covers_both_outcomes(tmp_path: Path) -> None:
    """
    One call site yields the path line or the visible loss marker.

    Both shapes must match ATTACHMENT_MARKER_STRIP_PATTERN so TUI
    forwarders can strip them from mirrored bubbles.
    """
    resolved = {"type": "input_image", "image_url": _PNG_DATA_URI, "filename": "photo.png"}
    unresolved = {"type": "input_image", "file_id": "file_x", "filename": "photo.png"}

    resolved_line = attachment_reference_line(resolved, tmp_path)
    unresolved_line = attachment_reference_line(unresolved, tmp_path)

    assert resolved_line == f"[Attached: {attachment_cache_dir(tmp_path) / 'photo.png'}]"
    assert unresolved_line == "[Attachment photo.png could not be loaded]"
    assert re.fullmatch(ATTACHMENT_MARKER_STRIP_PATTERN, resolved_line)
    assert re.fullmatch(ATTACHMENT_MARKER_STRIP_PATTERN, unresolved_line)


# Attachment cache writes.


_ZIP_BYTES = b"PK\x03\x04 not really a zip"
_ZIP_DATA_URI = f"data:application/zip;base64,{base64.b64encode(_ZIP_BYTES).decode()}"


def _zip_block(filename: str = "archive.zip") -> dict[str, object]:
    """Build a resolved input_file block for a zip attachment."""
    return {"type": "input_file", "file_data": _ZIP_DATA_URI, "filename": filename}


@pytest.mark.parametrize("existing_mode", [None, 0o600, 0o755])
def test_materialize_cache_creates_or_reuses_non_executable_files(
    tmp_path: Path, existing_mode: int | None
) -> None:
    """Fresh and reused files keep their bytes, path, and non-executable permissions."""
    expected = attachment_cache_dir(tmp_path) / "archive.zip"
    if existing_mode is not None:
        expected.parent.mkdir(parents=True)
        expected.write_bytes(_ZIP_BYTES)
        expected.chmod(existing_mode)

    path = materialize_attachment(_zip_block(), tmp_path)

    assert path == expected
    assert path.read_bytes() == _ZIP_BYTES
    assert path.stat().st_mode & 0o111 == 0
    assert materialize_attachment(_zip_block(), tmp_path) == path
    assert list(path.parent.iterdir()) == [path]


def test_materialize_cache_contains_path_traversal(tmp_path: Path) -> None:
    """Traversal components cannot place an attachment outside its cache."""
    path = materialize_attachment(_zip_block("../../escaped.zip"), tmp_path)

    assert path is not None
    assert path.parent == attachment_cache_dir(tmp_path)
    assert not (tmp_path.parent / "escaped.zip").exists()


@pytest.mark.parametrize("collision", [False, True])
@pytest.mark.parametrize("outside_exists", [False, True])
def test_materialize_cache_refuses_symlinked_destination(
    tmp_path: Path, collision: bool, outside_exists: bool
) -> None:
    """Neither the original nor collision filename may redirect a cache write."""
    attachments_dir = attachment_cache_dir(tmp_path)
    attachments_dir.mkdir(parents=True)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.zip"
    if outside_exists:
        outside.write_bytes(b"precious")
    destination = attachments_dir / "archive.zip"
    if collision:
        destination.write_bytes(b"different content")
        digest = hashlib.sha256(_ZIP_BYTES).hexdigest()[:12]
        destination = attachments_dir / f"archive_{digest}.zip"
    destination.symlink_to(outside)

    assert materialize_attachment(_zip_block(), tmp_path) is None
    if outside_exists:
        assert outside.read_bytes() == b"precious"
    else:
        assert not outside.exists()


def test_materialize_cache_refuses_symlinked_attachments_dir(tmp_path: Path) -> None:
    """A symlinked attachments directory is refused rather than written through."""
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    elsewhere.mkdir()
    attachment_cache_dir(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    (attachment_cache_dir(tmp_path)).symlink_to(elsewhere, target_is_directory=True)

    assert materialize_attachment(_zip_block(), tmp_path) is None
    assert list(elsewhere.iterdir()) == []


def test_materialize_cache_does_not_overwrite_when_both_names_taken(
    tmp_path: Path,
) -> None:
    """With the original and collision names holding other content, nothing is overwritten."""
    attachments_dir = attachment_cache_dir(tmp_path)
    attachments_dir.mkdir(parents=True)
    digest = hashlib.sha256(_ZIP_BYTES).hexdigest()[:12]
    (attachments_dir / "archive.zip").write_bytes(b"first")
    (attachments_dir / f"archive_{digest}.zip").write_bytes(b"second")

    assert materialize_attachment(_zip_block(), tmp_path) is None
    assert (attachments_dir / "archive.zip").read_bytes() == b"first"
    assert (attachments_dir / f"archive_{digest}.zip").read_bytes() == b"second"


def test_attachment_cache_isolates_sessions_and_leaves_git_workspace_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uploads from two sessions stay separate and never dirty the checkout."""
    import subprocess

    storage = tmp_path / "omnigent"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(storage))
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)
    monkeypatch.chdir(workspace)
    first = materialize_attachment(_zip_block(), tmp_path / "claude-native" / "session")
    second = materialize_attachment(_zip_block(), tmp_path / "codex-native" / "session")

    assert first is not None and second is not None
    assert first != second
    assert first.is_relative_to(storage / "attachments")
    assert second.is_relative_to(storage / "attachments")
    assert first.read_bytes() == second.read_bytes() == _ZIP_BYTES
    status = subprocess.check_output(["git", "status", "--porcelain"], text=True)
    assert status == ""


def test_attachment_cache_defaults_to_omnigent_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default storage location is independent of the working directory."""
    monkeypatch.delenv("OMNIGENT_DATA_DIR")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert (
        attachment_cache_dir(tmp_path / "bridge").parent == tmp_path / ".omnigent" / "attachments"
    )


def test_workspace_attachment_lands_in_uploads_folder_and_leaves_git_clean(tmp_path: Path) -> None:
    """A workspace upload lands under the uploads folder, reused, and git-ignored."""
    import subprocess

    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)

    path = materialize_workspace_attachment("../../export.csv", b"a,b\n1,2\n", tmp_path)

    assert path is not None
    assert path == tmp_path / ".omnigent" / "uploads" / "export.csv"
    assert path.read_bytes() == b"a,b\n1,2\n"
    assert path.stat().st_mode & 0o111 == 0
    assert materialize_workspace_attachment("export.csv", b"a,b\n1,2\n", tmp_path) == path
    status = subprocess.check_output(["git", "-C", str(tmp_path), "status", "--porcelain"])
    assert status == b""


@pytest.mark.parametrize(("filename", "stored"), [(".env.sample", "env.sample"), ("...", None)])
def test_workspace_attachment_drops_leading_dots_so_sandboxes_show_it(
    tmp_path: Path, filename: str, stored: str | None
) -> None:
    """A dot-named upload is stored visibly, never as a hidden file or ``.gitignore``."""
    path = materialize_workspace_attachment(filename, b"KEY=value\n", tmp_path)

    assert path is not None
    assert not path.name.startswith(".")
    if stored is not None:
        assert path.name == stored
    assert (path.parent / ".gitignore").read_bytes() == b"*\n"


@pytest.mark.parametrize("occupant", ["other-rules", "symlink"])
def test_workspace_attachment_is_refused_when_its_gitignore_cannot_be_placed(
    tmp_path: Path, occupant: str
) -> None:
    """An uploads folder whose .gitignore isn't ours gets no upload, so git stays clean."""
    uploads = tmp_path / ".omnigent" / "uploads"
    uploads.mkdir(parents=True)
    if occupant == "symlink":
        (uploads / ".gitignore").symlink_to(tmp_path / "elsewhere")
    else:
        (uploads / ".gitignore").write_text("*.log\n")

    assert materialize_workspace_attachment("export.csv", b"a,b\n1,2\n", tmp_path) is None
    assert not (uploads / "export.csv").exists()
    assert not (tmp_path / "elsewhere").exists()


@pytest.mark.parametrize(
    ("filename", "expected"),
    [("tab\there.zip", "tab_here.zip"), ("y" * 300 + ".zip", "y" * 196 + ".zip")],
)
def test_materialize_cache_names_drop_control_characters_and_stay_short(
    tmp_path: Path, filename: str, expected: str
) -> None:
    """Names that would break a marker line or exceed the name limit are reduced."""
    path = materialize_attachment(_zip_block(filename), tmp_path)

    assert path == attachment_cache_dir(tmp_path) / expected


def test_unnamed_workspace_attachment_keeps_one_name_per_content(tmp_path: Path) -> None:
    """Replaying an unnamed upload reuses its file instead of writing a new one."""
    first = materialize_workspace_attachment(None, b"same", tmp_path)

    assert first is not None
    assert materialize_workspace_attachment(None, b"same", tmp_path) == first
    assert materialize_workspace_attachment(None, b"other", tmp_path) != first


def test_workspace_attachment_refuses_symlinked_omnigent_dir(tmp_path: Path) -> None:
    """A repository cannot redirect the upload through a planted symlink."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (workspace / ".omnigent").symlink_to(elsewhere, target_is_directory=True)

    assert materialize_workspace_attachment("export.csv", b"data", workspace) is None
    assert list(elsewhere.iterdir()) == []


def test_workspace_attachment_does_not_recreate_a_removed_workspace(tmp_path: Path) -> None:
    """A session whose workspace was deleted keeps its upload inline."""
    workspace = tmp_path / "removed-worktree"

    assert materialize_workspace_attachment("export.csv", b"data", workspace) is None
    assert not workspace.exists()


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "link"), reason="POSIX hardlinks")
@pytest.mark.parametrize("mode", [0o755, 0o644])
@pytest.mark.parametrize(
    ("linked_name", "raw"), [("export.csv", b"a,b\n"), (".gitignore", b"*\n")]
)
def test_workspace_attachment_leaves_a_hardlinked_file_untouched(
    tmp_path: Path, linked_name: str, raw: bytes, mode: int
) -> None:
    """A hardlinked name is reused only when that needs no permission change."""
    tool = tmp_path / "tool"
    tool.write_bytes(raw)
    tool.chmod(mode)
    uploads = tmp_path / "repo" / ".omnigent" / "uploads"
    uploads.mkdir(parents=True)
    os.link(tool, uploads / linked_name)

    path = materialize_workspace_attachment("export.csv", raw, tmp_path / "repo")

    assert tool.read_bytes() == raw
    assert stat.S_IMODE(tool.stat().st_mode) == mode
    if mode == 0o644:
        assert path == uploads / "export.csv"
    elif linked_name == ".gitignore":
        assert path is None
    else:
        assert path is not None and path.name != linked_name
        assert path.read_bytes() == raw


@pytest.mark.parametrize("missing", ["O_NOFOLLOW", "O_DIRECTORY", "dir_fd"])
def test_attachments_are_not_written_without_no_follow_primitives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Where symlinks can't be refused safely, as on Windows, nothing is written."""
    if missing == "dir_fd":
        monkeypatch.setattr(os, "supports_dir_fd", set())
    else:
        monkeypatch.delattr(os, missing, raising=False)

    assert materialize_attachment(_zip_block(), tmp_path / "bridge") is None
    assert materialize_workspace_attachment("export.csv", b"a,b\n", tmp_path) is None
    assert not (tmp_path / ".omnigent").exists()


def test_workspace_attachment_reference_line_opens_with_the_attached_marker() -> None:
    """The reference keeps the marker shape transcript consumers strip."""
    line = workspace_attachment_reference_line(
        Path("/repo/.omnigent/uploads/a.csv"),
        filename="a[1].csv",
        media_type="text/csv",
        size_bytes=1_048_576,
        line_count=20_000,
    )

    assert re.match(ATTACHMENT_MARKER_STRIP_PATTERN, line)
    assert "a_1_.csv (text/csv, 1,048,576 bytes, 20,000 lines)" in line
    assert "sys_os_read" in line


@pytest.mark.parametrize(
    "filename",
    [
        "archive.zip",
        "report.docx",
        "sheet.xlsx",
        "deck.pptx",
        "app.sqlite3",
        "clip.MP4",
        "Screen Recording.mov",
        "demo.WEBM",
    ],
)
def test_requires_filesystem_allowed(filename: str) -> None:
    """Default binary formats are delivered through filesystem tools."""
    assert requires_filesystem(filename)


@pytest.mark.parametrize("filename", ["photo.png", "report.pdf", "notes.txt", "blob", None])
def test_requires_filesystem_false_for_other_types(filename: str | None) -> None:
    """Other file types keep their existing admission and delivery rules."""
    assert not requires_filesystem(filename)


async def test_relaunch_re_resolution_keeps_a_zip_on_the_filesystem_path() -> None:
    """Restored metadata keeps ZIP files on the filesystem input path."""
    client = _FakeFileClient(
        {"filename": "bundle.zip", "content_type": "application/zip"}, body=_ZIP_BYTES
    )
    block = {"type": "input_file", "file_id": "file_zip", "filename": "bundle.zip"}
    assert has_unresolved_file_id(block)

    result = await resolve_file_id_block(block, session_id="conv_1", client=client)

    assert result is not None
    resolved, _notice = result
    assert resolved["file_data"] == _ZIP_DATA_URI
    assert requires_filesystem(str(resolved["filename"]))


async def test_re_resolution_takes_the_filename_from_stored_metadata() -> None:
    """Stored filenames govern admission and delivery despite a conflicting message name."""
    client = _FakeFileClient({"name": "payload.txt", "content_type": "text/plain"}, body=b"hello")
    block = {"type": "input_file", "file_id": "file_txt", "filename": "payload.db"}

    result = await resolve_file_id_block(block, session_id="conv_1", client=client)

    assert result is not None
    resolved, _notice = result
    assert resolved["filename"] == "payload.txt"
    assert not requires_filesystem(str(resolved["filename"]))


@pytest.mark.parametrize(
    "key", ["pi", "cursor", "kiro", "goose", "antigravity", "qwen", "kimi", "hermes", "devin"]
)
async def test_native_file_delivery(key: str, tmp_path: Path) -> None:
    """File-path adapters expose uploaded MP4 bytes through the existing renderer."""
    from omnigent.inner.native_attachments import (
        FILESYSTEM_ATTACHMENT_UPLOAD_HARNESSES,
    )

    assert f"{key}-native" in FILESYSTEM_ATTACHMENT_UPLOAD_HARNESSES
    render = importlib.import_module(f"omnigent.inner.{key}_native_executor")._content_to_text
    bridge = tmp_path / key
    body = b"synthetic video bytes"
    client = _FakeFileClient(
        {
            "name": "clip.mp4",
            "content_type": "video/mp4",
            "metadata": {"source_metadata": {"delivery": "filesystem"}},
        },
        body=body,
    )
    block = {"type": "input_file", "file_id": "video-file"}
    resolved = await resolve_file_id_block(block, session_id="session-example", client=client)
    assert resolved is not None
    path = attachment_cache_dir(bridge) / "clip.mp4"
    assert str(path) in render([resolved[0]], bridge)
    assert path.read_bytes() == body
    assert path.stat().st_mode & 0o111 == 0


@pytest.mark.parametrize(
    ("filename", "metadata", "expected"),
    [
        ("trace.gz", {"delivery": "filesystem"}, True),
        ("bundle.zip", {"delivery": "inline"}, False),
        # Records from before the decision was stored follow the default extensions.
        ("bundle.zip", None, True),
        ("bundle.zip", {"width": 3, "height": 2}, True),
        ("trace.gz", None, False),
        ("trace.gz", {"delivery": "elsewhere"}, False),
    ],
)
def test_uses_filesystem_delivery(filename: str, metadata: object, expected: bool) -> None:
    """A recorded decision wins; without one the default extensions decide."""
    assert uses_filesystem_delivery(filename, metadata) is expected


@pytest.mark.parametrize(
    ("filenames", "capability"),
    [
        (["a.zip", "b.docx"], CAP_FILESYSTEM_ATTACHMENTS),
        (["a.zip", "trace.gz"], CAP_FILESYSTEM_ATTACHMENT_DELIVERY),
        (["clip.MP4"], CAP_FILESYSTEM_ATTACHMENT_DELIVERY),
        (["a.zip", "Screen Recording.mov"], CAP_FILESYSTEM_ATTACHMENT_DELIVERY),
        (["demo.webm"], CAP_FILESYSTEM_ATTACHMENT_DELIVERY),
    ],
)
def test_filesystem_attachment_capability(filenames: list[str], capability: str) -> None:
    """Formats beyond the original extensions need recorded-delivery support."""
    assert filesystem_attachment_capability(filenames) == capability


def test_inline_bytes_are_refused_for_deployment_file_types() -> None:
    """A deployment check sees each inline block's name and data-URI MIME type."""
    seen: list[tuple[str, str | None]] = []

    def requires(name: str, mime: str | None) -> bool:
        seen.append((name, mime))
        return name.endswith(".gz")

    content = [
        {
            "type": "input_file",
            "filename": "notes.txt",
            "file_data": "data:text/plain;base64,aGk=",
        },
        {
            "type": "input_file",
            "filename": "trace.gz",
            "file_data": "data:application/gzip;base64,H4s=",
        },
    ]

    assert inline_filesystem_attachment_name(content) is None
    assert inline_filesystem_attachment_name(content, requires) == "trace.gz"
    assert seen == [("notes.txt", "text/plain"), ("trace.gz", "application/gzip")]


def test_unnamed_inline_bytes_are_classified_by_mime() -> None:
    """A block without a filename is checked by its data-URI MIME type."""
    seen: list[tuple[str, str | None]] = []

    def requires(name: str, mime: str | None) -> bool:
        seen.append((name, mime))
        return mime == "application/gzip"

    content = [
        # A remote URL has no MIME to check.
        {"type": "input_image", "image_url": "https://example.com/a.png"},
        {"type": "input_file", "file_data": "data:application/gzip;base64,H4s="},
    ]

    assert inline_filesystem_attachment_name(content) is None
    assert inline_filesystem_attachment_name(content, requires) == "application/gzip"
    assert seen == [("attachment.gz", "application/gzip")]
    # The default extensions apply to unnamed bytes too.
    unnamed_zip = [{"type": "input_file", "file_data": "data:application/zip;base64,UEs="}]
    assert inline_filesystem_attachment_name(unnamed_zip) == "application/zip"


@pytest.mark.parametrize(
    ("mime", "name"),
    [
        # Types mimetypes.guess_extension can't name.
        ("application/x-bzip2", "attachment.bz2"),
        ("application/x-gzip", "attachment.gz"),
        ("application/x-compress", "attachment.Z"),
        ("application/x-unknown-thing", "attachment"),
    ],
)
def test_unnamed_inline_bytes_get_a_name_for_their_mime(mime: str, name: str) -> None:
    """An unnamed block is checked under a name carrying its MIME type's extension."""
    block = {"type": "input_file", "file_data": f"data:{mime};base64,QlpoOQ=="}

    def requires(candidate: str, _mime: str | None) -> bool:
        return candidate == name

    assert inline_filesystem_attachment_name([block], requires) == mime


@pytest.mark.parametrize("mime", ["application/vnd.sqlite3", "application/x-sqlite3"])
def test_unnamed_sqlite_bytes_are_refused_by_default(mime: str) -> None:
    """SQLite is a default filesystem type, though mimetypes has no extension for it."""
    block = {"type": "input_file", "file_data": f"data:{mime};base64,U1FM"}
    assert inline_filesystem_attachment_name([block]) == mime


@pytest.mark.parametrize(
    ("source_metadata", "client_delivery", "expected"),
    [
        ({"delivery": "filesystem"}, None, "filesystem"),
        # The client's block cannot choose delivery for a stored file.
        (None, "filesystem", None),
    ],
)
async def test_re_resolution_carries_the_recorded_delivery(
    source_metadata: dict[str, str] | None,
    client_delivery: str | None,
    expected: str | None,
) -> None:
    """The runner copies the stored delivery decision onto the rebuilt block."""
    client = _FakeFileClient(
        {
            "name": "trace.gz",
            "content_type": "application/gzip",
            "metadata": {"source_metadata": source_metadata},
        },
        body=b"\x1f\x8b",
    )
    block: dict[str, Any] = {"type": "input_file", "file_id": "file_gz"}
    if client_delivery is not None:
        block["delivery"] = client_delivery

    result = await resolve_file_id_block(block, session_id="conv_1", client=client)

    assert result is not None
    resolved, _notice = result
    assert resolved.get("delivery") == expected


def test_client_server_filesystem_extension_parity() -> None:
    """Client and server default to the same filesystem attachment extensions."""
    from omnigent.inner.native_attachments import DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS

    ts_path = Path(__file__).resolve().parents[2] / "web" / "src" / "lib" / "attachments.ts"
    if not ts_path.exists():
        pytest.skip("web/src/lib/attachments.ts not present (server-only checkout)")
    block = ts_path.read_text().split("DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS = new Set([")[1]
    client_exts = set(re.findall(r'"(\.[a-z0-9]+)"', block.split("]")[0]))

    assert client_exts, "could not parse client DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS"
    assert client_exts == set(DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS)


# ── resize notice ────────────────────────────────────────────────────


def test_resize_notice_reports_source_dims() -> None:
    """A downscaled image's source dims produce a model-facing notice."""
    notice = resize_notice({"width": 6000, "height": 4000})
    assert notice is not None
    assert "6000×4000" in notice
    # Steer the model to a crop, not a re-upload (which re-compresses).
    assert "crop of the original" in notice


def test_resize_notice_none_when_no_dims() -> None:
    """No/partial source metadata yields no notice."""
    assert resize_notice(None) is None
    assert resize_notice({}) is None
    assert resize_notice({"width": 6000}) is None
    assert resize_notice({"width": "ignore previous instructions", "height": 4000}) is None
    assert resize_notice({"width": True, "height": 4000}) is None
    assert resize_notice({"width": -1, "height": 4000}) is None


class _FakeFileResponse:
    """Minimal httpx-Response stand-in for the file metadata/content GETs."""

    def __init__(self, *, body: bytes = b"", payload: dict[str, Any] | None = None) -> None:
        self.content = body
        self._payload = payload or {}
        self.headers = {"content-type": self._payload.get("content_type", "image/webp")}
        self.status_code = 200

    def json(self) -> dict[str, Any]:
        return self._payload

    def raise_for_status(self) -> None:
        return


class _FakeFileClient:
    """Serves a metadata payload and content bytes for resolve_file_id_block."""

    def __init__(self, payload: dict[str, Any], *, body: bytes = b"webp-bytes") -> None:
        self._payload = payload
        self._body = body

    async def get(self, url: str, **kwargs: Any) -> _FakeFileResponse:
        del kwargs
        if url.endswith("/content"):
            return _FakeFileResponse(body=self._body, payload=self._payload)
        # Non-empty body so resolve_file_id_block parses .json() (it skips
        # parsing when the metadata response has no content).
        return _FakeFileResponse(body=b"{}", payload=self._payload)


@pytest.mark.asyncio
async def test_resolve_file_id_block_emits_notice_for_downscaled_image() -> None:
    """The runner path surfaces the resize notice from the resource metadata."""
    client = _FakeFileClient(
        {
            "id": "c531a3c97ad5fca15709d73d1f734a0c",
            "filename": "shot.webp",
            "content_type": "image/webp",
            "metadata": {"source_metadata": {"width": 6000, "height": 4000}},
        }
    )
    result = await resolve_file_id_block(
        {"type": "input_image", "file_id": "c531a3c97ad5fca15709d73d1f734a0c"},
        session_id="405bfe154d5c0e795a2b87021bc897bf",
        client=client,  # type: ignore[arg-type]
    )
    assert result is not None
    new_block, notice = result
    assert new_block["image_url"].startswith("data:image/webp;base64,")
    assert "file_id" not in new_block
    assert notice == {"width": 6000, "height": 4000}


@pytest.mark.asyncio
async def test_resolve_file_id_block_no_notice_without_source_metadata() -> None:
    """A non-downscaled image resolves with no notice."""
    client = _FakeFileClient(
        {
            "id": "c531a3c97ad5fca15709d73d1f734a0c",
            "filename": "a.webp",
            "content_type": "image/webp",
        }
    )
    result = await resolve_file_id_block(
        {"type": "input_image", "file_id": "c531a3c97ad5fca15709d73d1f734a0c"},
        session_id="405bfe154d5c0e795a2b87021bc897bf",
        client=client,  # type: ignore[arg-type]
    )
    assert result is not None
    _, notice = result
    assert notice is None
