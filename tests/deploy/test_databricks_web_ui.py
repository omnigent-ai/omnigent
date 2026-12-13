"""The Databricks Apps deploy ships the SPA outside the wheel.

Databricks Apps uploads the app source directory as Workspace files, and the
Workspace import API rejects any single file over 10 MB. The built SPA is ~25 MB
of assets, which takes the main wheel over that cap and fails the deploy before
anything is uploaded. So ``build.sh`` moves the SPA out of the wheel's package
data and the deploy ships that archive as numbered ``src/web-ui.tar.gz.part-NNN``
files under the cap, which ``src/app.py`` joins, extracts, and points the server
at via ``OMNIGENT_WEB_UI_DIST``.

These tests pin each link in that chain, including the env var itself — the
server reads it at import time, so it is checked in a subprocess.
"""

from __future__ import annotations

import ast
import gzip
import importlib.util
import io
import itertools
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY_DIR = _ROOT / "deploy" / "databricks"
_DEPLOY_PY = _DEPLOY_DIR / "deploy.py"
_BUILD_SH = _DEPLOY_DIR / "build.sh"
_APP_PY = _DEPLOY_DIR / "src" / "app.py"


@pytest.fixture(scope="module")
def deploy_mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_databricks_deploy_webui", _DEPLOY_PY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_spa(root: Path, *, asset: bytes = b"x" * 32) -> Path:
    spa = root / "web-ui"
    (spa / "assets").mkdir(parents=True)
    (spa / "index.html").write_text("<!doctype html><title>omnigent</title>")
    (spa / "assets" / "index-abc123.js").write_bytes(asset)
    return spa


def _make_spa_archive(root: Path, *, asset: bytes = b"x" * 32) -> Path:
    spa = _make_spa(root, asset=asset)
    archive = root / "web-ui.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for path in spa.rglob("*"):
            tar.add(path, arcname=path.relative_to(spa))
    shutil.rmtree(spa)
    return archive


def _load_archive_extractor():
    """Load the side-effect-free archive helper without starting the app."""
    helper = _DEPLOY_DIR / "src" / "web_ui_archive.py"
    spec = importlib.util.spec_from_file_location("web_ui_archive_test", helper)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.extract_web_ui_archive, module


def test_server_honours_web_ui_dist_env(tmp_path: Path) -> None:
    """The whole scheme hinges on OMNIGENT_WEB_UI_DIST being respected."""
    spa = _make_spa(tmp_path)
    code = "import omnigent.server.app as m; print(m._WEB_UI_DIST)"
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=_ROOT,
        env={"PATH": "/usr/bin:/bin", "OMNIGENT_WEB_UI_DIST": str(spa)},
        check=True,
    )
    assert out.stdout.strip() == str(spa)


def test_app_py_extracts_web_ui_before_importing_server() -> None:
    """The extracted path is read at import time, so setup must come first."""
    source = _APP_PY.read_text()
    prepare_at = source.rindex("_prepare_web_ui()")
    import_at = source.index("from omnigent.server.app import create_app")
    assert prepare_at < import_at, "web UI setup is too late to take effect"
    assert "from web_ui_archive import extract_web_ui_archive" in source
    assert 'loose = here / "web-ui"' in source


def test_app_extractor_extracts_normal_archive(tmp_path: Path) -> None:
    extractor, _ = _load_archive_extractor()
    archive = _make_spa_archive(tmp_path)
    destination = tmp_path / "extracted"
    destination.mkdir()

    extractor([archive], destination)

    assert (destination / "index.html").is_file()
    assert (destination / "assets" / "index-abc123.js").is_file()


def _write_parts_split_at_member_boundaries(root: Path) -> list[Path]:
    """Write three parts, each an independent gzip member holding whole tar entries.

    Because every cut falls on an entry header, dropping the middle part leaves a
    well-formed tar stream that is merely missing one entry. tarfile reads that
    to the end without complaint, so only the contiguity check can refuse it.
    """
    members = {
        "index.html": b"<!doctype html><title>omnigent</title>",
        "assets/a.js": b"a" * 64,
        "assets/b.js": b"b" * 64,
    }
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    data = stream.getvalue()
    with tarfile.open(fileobj=io.BytesIO(data)) as reader:
        header_offsets = [member.offset for member in reader.getmembers()]
    bounds = [*header_offsets, len(data)]
    parts = []
    for index, (start, end) in enumerate(itertools.pairwise(bounds)):
        part = root / f"web-ui.tar.gz.part-{index:03d}"
        part.write_bytes(gzip.compress(data[start:end]))
        parts.append(part)
    assert len(parts) == len(members)
    return parts


def _write_byte_slices_of_one_archive(root: Path) -> list[Path]:
    """Split one small gzip archive into three raw byte slices, as deploy.py does."""
    data = _make_spa_archive(root).read_bytes()
    (root / "web-ui.tar.gz").unlink()
    size = -(-len(data) // 3)
    chunks = [data[start : start + size] for start in range(0, len(data), size)]
    assert len(chunks) == 3
    parts = []
    for index, chunk in enumerate(chunks):
        part = root / f"web-ui.tar.gz.part-{index:03d}"
        part.write_bytes(chunk)
        parts.append(part)
    return parts


def _load_deploy_module_at(root: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load a copy of deploy.py at ``<root>/deploy/databricks/`` so its real locators apply.

    ``_repo_root`` and ``_src_dir`` derive from the file's own location, so the
    copy resolves ``<root>/dist`` and ``<root>/deploy/databricks/src`` unchanged.
    """
    deploy_dir = root / "deploy" / "databricks"
    (deploy_dir / "src").mkdir(parents=True)
    deploy_copy = deploy_dir / "deploy.py"
    deploy_copy.write_text(_DEPLOY_PY.read_text())
    # Staging reads the app's archive limits from its own module.
    shutil.copy2(_DEPLOY_DIR / "src" / "web_ui_archive.py", deploy_dir / "src")
    name = f"_databricks_deploy_layout_{root.name}"
    spec = importlib.util.spec_from_file_location(name, deploy_copy)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("damage", ["drop-middle", "drop-last"])
def test_app_extractor_reports_a_damaged_part_as_a_fallback_error(
    tmp_path: Path, damage: str
) -> None:
    """app.py falls back on these errors; anything else would crash startup."""
    extractor, module = _load_archive_extractor()
    if damage == "drop-middle":
        parts = _write_parts_split_at_member_boundaries(tmp_path)
        parts[1].unlink()
    else:
        parts = _write_byte_slices_of_one_archive(tmp_path)
        parts[2].unlink()
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError):
        extractor(module.find_web_ui_archive_parts(tmp_path), destination)
    # Refused before extraction, so no partial web UI is left to serve.
    assert list(destination.iterdir()) == []


def _load_prepare_web_ui(app_dir: Path):
    """Return app.py's ``_prepare_web_ui`` as if app.py sat in ``app_dir``.

    Importing app.py would run Lakebase and server setup, so only that function
    is compiled from the module's AST. Its ``__file__`` points into ``app_dir``,
    which holds the archive parts it searches.
    """
    tree = ast.parse(_APP_PY.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_prepare_web_ui"
    )
    _, archive_module = _load_archive_extractor()
    namespace = {
        "__file__": str(app_dir / "app.py"),
        "os": os,
        "_Path": Path,
        "logger": logging.getLogger("omnigent-app"),
        "_find_web_ui_archive_parts": archive_module.find_web_ui_archive_parts,
        "_extract_web_ui_archive": archive_module.extract_web_ui_archive,
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(_APP_PY), "exec"), namespace)
    return namespace["_prepare_web_ui"]


def test_startup_falls_back_to_packaged_assets_on_damaged_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Damaged parts leave the web UI override unset and no extraction directory behind."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    parts = _write_byte_slices_of_one_archive(app_dir)
    parts[2].unlink()
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    # setenv first so monkeypatch restores the variable's absence at teardown.
    monkeypatch.setenv("OMNIGENT_WEB_UI_DIST", "placeholder")
    monkeypatch.delenv("OMNIGENT_WEB_UI_DIST")

    prepare_web_ui = _load_prepare_web_ui(app_dir)
    with caplog.at_level(logging.WARNING, logger="omnigent-app"):
        prepare_web_ui()

    assert "OMNIGENT_WEB_UI_DIST" not in os.environ
    assert "failed to extract" in caplog.text
    assert list(temp_root.iterdir()) == []


def test_app_extractor_refuses_a_stream_whose_crc_does_not_match(tmp_path: Path) -> None:
    """Only the full-stream check reads the gzip trailer that tarfile may never reach."""
    extractor, module = _load_archive_extractor()
    data = bytearray(_make_spa_archive(tmp_path).read_bytes())
    data[-8] ^= 0xFF  # The trailer's CRC-32 of the uncompressed data.
    (tmp_path / "web-ui.tar.gz").unlink()
    size = len(data) // 2 + 1
    for index in range(2):
        part = tmp_path / f"web-ui.tar.gz.part-{index:03d}"
        part.write_bytes(bytes(data[index * size : (index + 1) * size]))
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError):
        extractor(module.find_web_ui_archive_parts(tmp_path), destination)
    assert list(destination.iterdir()) == []


def test_app_extractor_refuses_more_parts_than_it_joins(tmp_path: Path) -> None:
    extractor, module = _load_archive_extractor()
    for index in range(module.MAX_ARCHIVE_PARTS + 1):
        (tmp_path / f"web-ui.tar.gz.part-{index:03d}").write_bytes(b"p")
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError, match="too many parts"):
        extractor(module.find_web_ui_archive_parts(tmp_path), destination)
    assert list(destination.iterdir()) == []


def test_app_extractor_stops_copying_past_the_compressed_size_limit(tmp_path: Path) -> None:
    extractor, module = _load_archive_extractor()
    part = tmp_path / "web-ui.tar.gz.part-000"
    with part.open("wb") as handle:  # Sparse, so no large payload is built in memory.
        handle.truncate(module.MAX_COMPRESSED_BYTES + 1)
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError, match="compressed size limit"):
        extractor([part], destination)
    assert list(destination.iterdir()) == []


def test_app_extractor_refuses_a_stream_that_expands_past_the_tar_it_holds(
    tmp_path: Path,
) -> None:
    """tarfile stops at the end-of-archive blocks; the stream check reads on to its end."""
    extractor, module = _load_archive_extractor()
    small = io.BytesIO()
    with tarfile.open(fileobj=small, mode="w") as tar:
        info = tarfile.TarInfo("index.html")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"ok"))
    archive = tmp_path / "web-ui.tar.gz"
    with gzip.GzipFile(archive, "wb", compresslevel=1) as stream:
        stream.write(small.getvalue())
        zeros = b"\0" * (1024 * 1024)
        for _ in range(module._MAX_TAR_STREAM_BYTES // len(zeros) + 2):
            stream.write(zeros)
    assert archive.stat().st_size < module.MAX_COMPRESSED_BYTES
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError, match="expands beyond"):
        extractor([archive], destination)
    assert list(destination.iterdir()) == []


def test_app_extractor_rejects_oversize_expansion_before_writing(tmp_path: Path) -> None:
    extractor, module = _load_archive_extractor()
    archive = tmp_path / "web-ui.tar.gz"
    payload = b"x" * (module.MAX_MEMBER_BYTES + 1)
    info = tarfile.TarInfo("assets/bomb.js")
    info.size = len(payload)
    with tarfile.open(archive, "w:gz") as tar:
        tar.addfile(info, io.BytesIO(payload))
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError, match="10 MB limit"):
        extractor([archive], destination)
    assert not any(destination.iterdir())


def test_app_extractor_rejects_aggregate_expansion_before_writing(tmp_path: Path) -> None:
    extractor, module = _load_archive_extractor()
    archive = tmp_path / "web-ui.tar.gz"
    member_bytes = 1024 * 1024
    member_count = module.MAX_EXTRACTED_BYTES // member_bytes + 1
    with tarfile.open(archive, "w:gz") as tar:
        for index in range(member_count):
            info = tarfile.TarInfo(f"assets/chunk-{index}.js")
            info.size = member_bytes
            tar.addfile(info, io.BytesIO(b"x" * member_bytes))
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError, match="web UI size limit"):
        extractor([archive], destination)
    assert not any(destination.iterdir())


def test_app_extractor_rejects_too_many_members_before_writing(tmp_path: Path) -> None:
    extractor, module = _load_archive_extractor()
    archive = tmp_path / "web-ui.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for index in range(module.MAX_MEMBERS + 1):
            tar.addfile(tarfile.TarInfo(f"assets/chunk-{index}.js"))
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(ValueError, match="too many members"):
        extractor([archive], destination)
    assert not any(destination.iterdir())


def test_app_extractor_rejects_traversal(tmp_path: Path) -> None:
    extractor, _ = _load_archive_extractor()
    archive = tmp_path / "web-ui.tar.gz"
    info = tarfile.TarInfo("../escaped.js")
    info.size = 1
    with tarfile.open(archive, "w:gz") as tar:
        tar.addfile(info, io.BytesIO(b"x"))
    destination = tmp_path / "extracted"
    destination.mkdir()

    with pytest.raises(tarfile.FilterError):
        extractor([archive], destination)
    assert not (tmp_path / "escaped.js").exists()


def test_build_sh_archives_spa_out_of_the_wheel() -> None:
    source = _BUILD_SH.read_text()
    assert 'tar -czf "${REPO_ROOT}/dist/web-ui.tar.gz"' in source
    # The archive has to be created while the SPA build is in scope, before uv build.
    assert source.index("EXTERNALIZE_WEB_UI") < source.index("uv build --wheel --out-dir dist/ .")


def test_build_sh_opts_the_backend_out_of_rebuilding_the_spa() -> None:
    """setup.py rebuilds the SPA into the package when the bundle is missing.

    Without the opt-out it puts the assets straight back into the wheel, undoing
    the archive, so the externalization has to happen before any wheel build.
    """
    source = _BUILD_SH.read_text()
    assert "export OMNIGENT_SKIP_WEB_UI=true" in source
    assert source.index("export OMNIGENT_SKIP_WEB_UI=true") < source.index(
        "uv build --wheel --out-dir dist/ sdks/python-client/"
    )


def test_build_sh_archives_the_spa_and_opts_out_when_run_for_real(tmp_path: Path) -> None:
    """Execute the real script with fake ``pnpm``/``uv`` and check both effects.

    Text assertions cannot show that the archive and the opt-out happen
    together on the full-UI path, which is the whole invariant: the SPA ends up
    outside the wheel *and* the wheel hook does not put it back.
    """
    repo = tmp_path / "repo"
    script = repo / "deploy" / "databricks" / "build.sh"
    script.parent.mkdir(parents=True)
    shutil.copyfile(_BUILD_SH, script)

    command_log = tmp_path / "commands.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # `pnpm --filter web run build` is what produces the SPA bundle.
    _write_executable(
        fake_bin / "pnpm",
        "#!/usr/bin/env bash\n"
        'printf "pnpm|%s\\n" "$*" >> "$COMMAND_LOG"\n'
        'if [[ "$*" == *"run build"* ]]; then\n'
        "  mkdir -p omnigent/server/static/web-ui/assets\n"
        '  echo "<html></html>" > omnigent/server/static/web-ui/index.html\n'
        '  echo "chunk" > omnigent/server/static/web-ui/assets/index-abc.js\n'
        "fi\n",
    )
    _write_executable(
        fake_bin / "uv",
        "#!/usr/bin/env bash\n"
        'printf "uv|%s|%s\\n" "${OMNIGENT_SKIP_WEB_UI-<unset>}" "$*" >> "$COMMAND_LOG"\n'
        "mkdir -p dist\n"
        "touch dist/fake.whl\n",
    )

    env = os.environ.copy()
    env.update(
        {
            "COMMAND_LOG": str(command_log),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "EXTERNALIZE_WEB_UI": "1",
        }
    )
    env.pop("OMNIGENT_SKIP_WEB_UI", None)
    env.pop("SKIP_WEB_UI", None)

    subprocess.run(["bash", str(script)], cwd=repo, env=env, check=True)

    # The SPA moved out of the package tree into one archive.
    archive = repo / "dist" / "web-ui.tar.gz"
    assert archive.is_file()
    with tarfile.open(archive, "r:gz") as tar:
        names = {name.lstrip("./") for name in tar.getnames()}
        assert {"assets/index-abc.js", "index.html"} <= names
    assert not (repo / "omnigent" / "server" / "static" / "web-ui").exists()

    # And every wheel build saw the opt-out, so setup.py cannot rebuild it back in.
    uv_calls = [line for line in command_log.read_text().splitlines() if line.startswith("uv|")]
    assert len(uv_calls) == 3
    assert all(call.split("|", 2)[1] == "true" for call in uv_calls), uv_calls


def test_build_sh_uses_a_fixed_archive_destination() -> None:
    """The archive path is fixed, so no caller-controlled path is destructive."""
    source = _BUILD_SH.read_text()
    assert "dist/web-ui.tar.gz" in source
    assert 'rm -rf "${REPO_ROOT}/dist/web-ui" "${REPO_ROOT}/dist/web-ui.tar.gz"' in source
    assert "WEB_UI_OUT_NAME" not in source


def test_build_sh_leaves_the_spa_in_the_wheel_without_externalize(tmp_path: Path) -> None:
    """Externalization is opt-in: an ordinary build is unchanged.

    Without ``EXTERNALIZE_WEB_UI`` the SPA stays in the package tree and the
    wheel hook is not opted out, so a plain ``build.sh`` behaves as on main.
    """
    repo = tmp_path / "repo"
    script = repo / "deploy" / "databricks" / "build.sh"
    script.parent.mkdir(parents=True)
    shutil.copyfile(_BUILD_SH, script)

    command_log = tmp_path / "commands.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_executable(
        fake_bin / "pnpm",
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *"run build"* ]]; then\n'
        "  mkdir -p omnigent/server/static/web-ui\n"
        '  echo "<html></html>" > omnigent/server/static/web-ui/index.html\n'
        "fi\n",
    )
    _write_executable(
        fake_bin / "uv",
        "#!/usr/bin/env bash\n"
        'printf "uv|%s\\n" "${OMNIGENT_SKIP_WEB_UI-<unset>}" >> "$COMMAND_LOG"\n'
        "mkdir -p dist\n"
        "touch dist/fake.whl\n",
    )

    env = os.environ.copy()
    env.update({"COMMAND_LOG": str(command_log), "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}"})
    env.pop("OMNIGENT_SKIP_WEB_UI", None)
    env.pop("SKIP_WEB_UI", None)
    env.pop("EXTERNALIZE_WEB_UI", None)

    subprocess.run(["bash", str(script)], cwd=repo, env=env, check=True)

    assert (repo / "omnigent" / "server" / "static" / "web-ui" / "index.html").is_file()
    uv_calls = [line for line in command_log.read_text().splitlines() if line.startswith("uv|")]
    assert uv_calls == ["uv|<unset>"] * 3, uv_calls


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


def test_setup_py_honours_the_web_ui_opt_out() -> None:
    """The opt-out build.sh relies on must keep working."""
    source = (_ROOT / "setup.py").read_text()
    assert 'os.environ.get("OMNIGENT_SKIP_WEB_UI") == "true"' in source


def test_build_wheels_requests_the_spa_archive_outside_the_wheel(
    deploy_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, str] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> None:
        captured.update(kwargs["env"])  # type: ignore[arg-type]
        (tmp_path / "dist").mkdir(exist_ok=True)
        (tmp_path / "dist" / "omnigent-1.0-py3-none-any.whl").write_bytes(b"w")

    monkeypatch.setattr(deploy_mod, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(deploy_mod.subprocess, "run", fake_run)

    deploy_mod._build_wheels(skip_web_ui=False)
    assert captured["EXTERNALIZE_WEB_UI"] == "1"
    assert "SKIP_WEB_UI" not in captured

    captured.clear()
    deploy_mod._build_wheels(skip_web_ui=True)
    assert captured["SKIP_WEB_UI"] == "1"
    assert "EXTERNALIZE_WEB_UI" not in captured


def test_build_wheels_mode_ignores_the_ambient_environment(
    deploy_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The flag decides the build mode, not whatever the caller exported.

    An ambient ``SKIP_WEB_UI=1`` left over from an earlier API-only build would
    otherwise be inherited through ``os.environ.copy()`` and make ``build.sh``
    skip the SPA for a deploy that explicitly asked to include it. The mirror
    case matters too: a stale ``EXTERNALIZE_WEB_UI`` must not make an API-only
    build try to package a bundle that was never built.
    """
    captured: dict[str, str] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> None:
        captured.update(kwargs["env"])  # type: ignore[arg-type]
        (tmp_path / "dist").mkdir(exist_ok=True)
        (tmp_path / "dist" / "omnigent-1.0-py3-none-any.whl").write_bytes(b"w")

    monkeypatch.setattr(deploy_mod, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(deploy_mod.subprocess, "run", fake_run)

    monkeypatch.setenv("SKIP_WEB_UI", "1")
    monkeypatch.setenv("EXTERNALIZE_WEB_UI", "stale")

    deploy_mod._build_wheels(skip_web_ui=False)
    assert "SKIP_WEB_UI" not in captured
    assert captured["EXTERNALIZE_WEB_UI"] == "1"

    captured.clear()
    deploy_mod._build_wheels(skip_web_ui=True)
    assert captured["SKIP_WEB_UI"] == "1"
    assert "EXTERNALIZE_WEB_UI" not in captured


def test_stage_web_ui_replaces_a_stale_loose_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A prior loose deployment must not leave orphaned chunks behind."""
    deploy_mod = _load_deploy_module_at(tmp_path, monkeypatch)
    dist = tmp_path / "dist"
    dist.mkdir()
    archive = _make_spa_archive(dist)
    src = tmp_path / "deploy" / "databricks" / "src"
    (src / "web-ui" / "assets").mkdir(parents=True)
    (src / "web-ui" / "assets" / "index-STALE.js").write_text("old")
    # Leftovers from an unsplit deploy and from a deploy with more parts.
    (src / "web-ui.tar.gz").write_bytes(b"stale")
    (src / "web-ui.tar.gz.part-003").write_bytes(b"stale")

    staged = deploy_mod._stage_web_ui(skip_web_ui=False)

    assert staged == [src / "web-ui.tar.gz.part-000"]
    assert not (src / "web-ui").exists()
    assert sorted(path.name for path in src.glob("web-ui*")) == ["web-ui.tar.gz.part-000"]
    # Reading the app's limits must not leave a bytecode cache in the upload.
    assert not (src / "__pycache__").exists()
    assert (src / "web-ui.tar.gz.part-000").read_bytes() == archive.read_bytes()


def test_stage_web_ui_skip_web_ui_clears_assets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An API-only deploy must not leave a previous SPA behind."""
    deploy_mod = _load_deploy_module_at(tmp_path, monkeypatch)
    src = tmp_path / "deploy" / "databricks" / "src"
    _make_spa_archive(tmp_path / "dist")
    (src / "web-ui").mkdir()
    (src / "web-ui.tar.gz").write_bytes(b"stale")
    (src / "web-ui.tar.gz.part-000").write_bytes(b"stale")

    # Even if --skip-build leaves an old archive in dist/, API-only staging
    # must clear every form from the app source and not copy it back.
    assert deploy_mod._dist_web_ui_archive() == tmp_path / "dist" / "web-ui.tar.gz"
    assert deploy_mod._stage_web_ui(skip_web_ui=True) == []

    assert not any(src.glob("web-ui*"))


def test_stage_web_ui_requires_a_build(
    deploy_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "dist").mkdir()
    src = tmp_path / "src"
    src.mkdir()
    monkeypatch.setattr(deploy_mod, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(deploy_mod, "_src_dir", lambda: src)

    assert deploy_mod._stage_web_ui(skip_web_ui=False) == []


def test_staging_refuses_an_archive_the_app_would_not_extract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    deploy_mod = _load_deploy_module_at(tmp_path, monkeypatch)
    _, module = _load_archive_extractor()
    dist = tmp_path / "dist"
    dist.mkdir()
    with (dist / "web-ui.tar.gz").open("wb") as handle:  # Sparse, past the app's limit.
        handle.truncate(module.MAX_COMPRESSED_BYTES + 1)
    src = tmp_path / "deploy" / "databricks" / "src"

    with pytest.raises(SystemExit, match="over the app's limit"):
        deploy_mod._stage_web_ui(skip_web_ui=False)
    assert not list(src.glob("web-ui.tar.gz.part-*"))


def test_oversize_archive_is_staged_in_parts_the_app_reassembles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An SPA archive over the Workspace file cap still deploys intact."""
    deploy_mod = _load_deploy_module_at(tmp_path, monkeypatch)
    dist = tmp_path / "dist"
    dist.mkdir()
    # Random bytes do not compress, so the archive itself exceeds the cap.
    asset = os.urandom(deploy_mod._WORKSPACE_FILE_LIMIT_BYTES)
    archive = _make_spa_archive(dist, asset=asset)
    assert archive.stat().st_size > deploy_mod._WORKSPACE_FILE_LIMIT_BYTES
    src = tmp_path / "deploy" / "databricks" / "src"

    staged = deploy_mod._stage_web_ui(skip_web_ui=False)
    deploy_mod._assert_app_files_under_limit()

    assert len(staged) > 1
    assert all(part.stat().st_size <= deploy_mod._WEB_UI_ARCHIVE_PART_BYTES for part in staged)
    assert b"".join(part.read_bytes() for part in staged) == archive.read_bytes()
    extractor, module = _load_archive_extractor()
    # A different, valid unsplit archive left beside the parts must not win.
    other = tmp_path / "other"
    other.mkdir()
    shutil.move(_make_spa_archive(other, asset=b"stale"), src / "web-ui.tar.gz")
    assert module.find_web_ui_archive_parts(src) == staged
    destination = tmp_path / "extracted"
    destination.mkdir()
    extractor(module.find_web_ui_archive_parts(src), destination)
    assert (destination / "assets" / "index-abc123.js").read_bytes() == asset
    assert (destination / "index.html").is_file()
    (src / "web-ui.tar.gz").unlink()

    # The cap still rejects any other oversize source file.
    (src / "oversize.whl").write_bytes(b"w" * (deploy_mod._WORKSPACE_FILE_LIMIT_BYTES + 1))
    with pytest.raises(SystemExit, match=r"10 MB per-file cap: oversize\.whl"):
        deploy_mod._assert_app_files_under_limit()
