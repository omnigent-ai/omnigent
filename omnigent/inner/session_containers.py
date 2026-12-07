"""Label the Docker containers a session starts, and remove them when it ends.

A session's shells get a ``docker`` wrapper first on PATH. It adds
``--label omnigent.session_id=<session>`` to ``docker run`` and ``docker create``
(and their ``docker container`` forms), then runs the real ``docker``. When the
session is archived or deleted, :func:`remove_stopped_session_containers` removes
that session's stopped containers. Running containers, and containers nobody
labelled, such as the ones test kits create through the Docker API, are left alone.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

_logger = logging.getLogger(__name__)

SESSION_LABEL_KEY = "omnigent.session_id"
WRAPPER_DIR_NAME = "omnigent-docker-bin"
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_PRUNE_TIMEOUT_S = 60.0

# Skips every wrapper directory on PATH, so a session started from inside another
# session labels its containers with its own ID only.
_WRAPPER_SCRIPT = """#!/bin/sh
# Labels the containers this session's `docker run` and `docker create` start, so
# they can be removed when the session ends. Other commands pass straight through.
label={label}
real=
saved_ifs=$IFS
IFS=:
set -f
for dir in $PATH; do
  case "$dir" in ''|*/{wrapper_dir}|*/{wrapper_dir}/) continue ;; esac
  if [ -f "$dir/docker" ] && [ -x "$dir/docker" ]; then real=$dir/docker; break; fi
done
set +f
IFS=$saved_ifs
if [ -z "$real" ]; then echo "docker: command not found" >&2; exit 127; fi
case "$1" in
  run|create) command=$1; shift; exec "$real" "$command" --label "$label" "$@" ;;
  container)
    case "$2" in
      run|create) command=$2; shift 2; exec "$real" container "$command" --label "$label" "$@" ;;
    esac ;;
esac
exec "$real" "$@"
"""


def real_docker(path: str | None) -> str | None:
    """The ``docker`` executable on *path*, skipping session wrappers; ``None`` if absent."""
    entries = [
        entry
        for entry in (path if path is not None else os.defpath).split(os.pathsep)
        if entry and Path(entry).name != WRAPPER_DIR_NAME
    ]
    return shutil.which("docker", path=os.pathsep.join(entries))


def prepare_session_docker_env(env: dict[str, str], private_dir: Path, session_id: str) -> bool:
    """Put the labelling ``docker`` wrapper first on *env*'s PATH.

    Skipped, returning ``False``, when *env* has no PATH, its PATH has no ``docker``
    (so ``command -v docker`` stays honest), or the wrapper can't be written.
    """
    path = env.get("PATH")
    if path is None or not _SESSION_ID.fullmatch(session_id) or real_docker(path) is None:
        return False
    bin_dir = private_dir / WRAPPER_DIR_NAME
    try:
        bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        wrapper = bin_dir / "docker"
        wrapper.write_text(
            _WRAPPER_SCRIPT.format(
                label=shlex.quote(f"{SESSION_LABEL_KEY}={session_id}"),
                wrapper_dir=WRAPPER_DIR_NAME,
            ),
            encoding="utf-8",
        )
        wrapper.chmod(0o700)
    except OSError:
        _logger.warning("Could not write the docker wrapper for session %s", session_id)
        return False
    rest = [entry for entry in path.split(os.pathsep) if entry != str(bin_dir)]
    env["PATH"] = os.pathsep.join([str(bin_dir), *rest])
    return True


def remove_stopped_session_containers(session_id: str) -> int:
    """Remove the stopped containers labelled with *session_id*; returns how many.

    ``docker container prune`` never touches a running or paused container. Without
    a ``docker`` CLI or a reachable daemon nothing is removed.
    """
    if not _SESSION_ID.fullmatch(session_id):
        return 0
    docker = real_docker(os.environ.get("PATH"))
    if docker is None:
        return 0
    command = [
        docker,
        "container",
        "prune",
        "--force",
        "--filter",
        f"label={SESSION_LABEL_KEY}={session_id}",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=_PRUNE_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        _logger.info("Could not remove session %s's stopped containers: %s", session_id, error)
        return 0
    if result.returncode != 0:
        _logger.info(
            "Could not remove session %s's stopped containers: %s",
            session_id,
            result.stderr.strip()[-300:],
        )
        return 0
    removed = sum(
        1 for line in result.stdout.splitlines() if _CONTAINER_ID.fullmatch(line.strip())
    )
    if removed:
        _logger.info("Removed %d stopped containers of ended session %s", removed, session_id)
    return removed
