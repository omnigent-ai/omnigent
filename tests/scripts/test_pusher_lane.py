"""One person's pull request runs beyond the limit take turns; everything else runs at once."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/ci/pusher-lane.sh"
RUN_ID = 1000


@pytest.mark.parametrize(
    ("event", "older", "expected"),
    [
        ("pull_request", 4, ""),
        ("pull_request", 5, "ci.yml-someone-0"),
        ("pull_request", 12, "ci.yml-someone-2"),
        ("pull_request", None, ""),
        ("push", 12, ""),
    ],
)
def test_lane(tmp_path, event, older, expected):
    statuses = ["queued", "in_progress", "pending"]
    newer = [{"id": RUN_ID + index, "status": "queued"} for index in range(100)]
    runs = [{"id": RUN_ID - 1, "status": "completed"}]
    runs += [{"id": index, "status": statuses[index % 3]} for index in range(older or 0)]
    response = tmp_path / "runs.json"
    if older is not None:
        pages = [{"workflow_runs": newer}, {"workflow_runs": runs}]
        response.write_text("\n".join(map(json.dumps, pages)))
    gh = tmp_path / "gh"
    # The filter is the last argument. Only --paginate reads past the first page (line).
    gh.write_text(
        f'#!/bin/bash\n[[ " $* " == *" --paginate "* ]] && last=2\n'
        f'set -eo pipefail\nhead -n "${{last:-1}}" "{response}" | jq "${{@: -1}}"\n'
    )
    gh.chmod(0o755)
    output = tmp_path / "output"
    subprocess.run(
        ["bash", str(SCRIPT)],
        env=os.environ
        | {
            "ACTOR": "someone",
            "EVENT_NAME": event,
            "GITHUB_OUTPUT": str(output),
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "REPO": "owner/repo",
            "RUN_ID": str(RUN_ID),
            "WORKFLOW": "ci.yml",
        },
        check=True,
    )
    assert output.read_text() == f"lane={expected}\n"
