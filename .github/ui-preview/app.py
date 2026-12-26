"""Entry point for the per-PR UI Preview app (Databricks Apps).

Unlike Omnigent's production Databricks deploy (``deploy/databricks/``, which
uses Lakebase Postgres + UC Volumes), this preview is deliberately *ephemeral
and self-contained* so a fresh app can be created and torn down per PR with no
external state: a SQLite database + local-disk artifact store under a temp dir.

There is no bundled LLM or runner. Omnigent executes agent turns on a runner
that the user connects from their own machine/sandbox (``omnigent host --server
<url>``), so the preview only needs to serve the web UI + API. A reviewer browses
the UI as-is, and can connect their own host to drive a real session.

The omnigent package ships as ``omnigent-package.tar.xz`` because its wheel is
over the upload cap; it is unpacked at startup, before anything imports omnigent.
The prebuilt web SPA is shipped separately as ``build.tar.xz`` and extracted into
the unpacked package so the server mounts it at ``/``.
"""

from __future__ import annotations

import logging
import os
import sys
import tarfile
from pathlib import Path

from preview_bundle import (
    PACKAGE_ARCHIVE_NAME,
    SPA_ARCHIVE_NAME,
    PackageArchiveError,
    unpack_package_archive,
)

logging.basicConfig(level=logging.INFO, stream=sys.stderr, force=True)
logger = logging.getLogger("omnigent-ui-preview")

HERE = Path(__file__).parent.resolve()
# Databricks Apps expects the app to listen on DATABRICKS_APP_PORT (8000 by
# convention); fall back to 8000 for local runs of this script.
PORT = int(os.environ.get("DATABRICKS_APP_PORT", "8000"))
WORK_DIR = Path(os.environ.get("OMNIGENT_PREVIEW_WORKDIR", "/tmp/omnigent-preview"))
DB_PATH = WORK_DIR / "omnigent.db"
ARTIFACT_DIR = WORK_DIR / "artifacts"
PACKAGE_DIR = WORK_DIR / "omnigent-package"


def _unpack_package() -> None:
    """Make the omnigent package importable from the archive, or stop the app.

    The server starts with exec, which keeps the environment, so PYTHONPATH
    carries the package into the server process too.
    """
    try:
        package_dir = unpack_package_archive(HERE / PACKAGE_ARCHIVE_NAME, PACKAGE_DIR)
    except PackageArchiveError as error:
        raise SystemExit(f"UI preview cannot start: {error}") from error
    logger.info("Unpacked %s into %s", PACKAGE_ARCHIVE_NAME, package_dir)
    sys.path.insert(0, str(package_dir))
    existing = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (str(package_dir), existing) if p)


def _extract_spa() -> None:
    """Extract the prebuilt SPA into the unpacked omnigent package.

    The build job ships ``build.tar.xz`` (containing a ``web-ui`` dir) next to
    this file; the server serves ``omnigent/server/static/web-ui`` at ``/``.
    """
    tar_path = HERE / SPA_ARCHIVE_NAME
    if not tar_path.is_file():
        logger.warning("No %s found at %s -- UI will be API-only", SPA_ARCHIVE_NAME, tar_path)
        return
    import omnigent.server

    target = Path(omnigent.server.__file__).parent / "static"
    target.mkdir(parents=True, exist_ok=True)
    logger.info("Extracting SPA from %s into %s", tar_path, target)
    with tarfile.open(tar_path) as tar:
        # filter="data" rejects path-traversal / unsafe members; the tarball is
        # built from fork-supplied UI output, and this is the 3.14 default.
        tar.extractall(target, filter="data")


def main() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    _unpack_package()
    _extract_spa()

    # The Databricks Apps proxy injects X-Forwarded-Email on every request, so
    # run in header auth mode (matches deploy/databricks/src/app.py) -- no login
    # page, and the proxy is the trust boundary.
    os.environ.setdefault("OMNIGENT_AUTH_PROVIDER", "header")

    cmd = [
        sys.executable,
        "-m",
        "omnigent.cli",
        "server",
        "--host",
        "0.0.0.0",
        "--port",
        str(PORT),
        "--database-uri",
        f"sqlite:///{DB_PATH}",
        "--artifact-location",
        str(ARTIFACT_DIR),
        "--no-open",
    ]
    logger.info("Starting Omnigent server: %s", " ".join(cmd))
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
