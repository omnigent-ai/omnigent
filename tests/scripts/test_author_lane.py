"""An author's pull requests beyond the limit take turns; everything else runs at once."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/ci/author-lane.sh"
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
    runs = [{"id": RUN_ID - 1, "status": "completed"}, {"id": RUN_ID, "status": "in_progress"}]
    runs += [{"id": RUN_ID + 1, "status": "queued"}]
    runs += [{"id": index, "status": statuses[index % 3]} for index in range(older or 0)]
    response = tmp_path / "runs.json"
    if older is not None:
        response.write_text(json.dumps({"workflow_runs": runs}))
    gh = tmp_path / "gh"
    # The script passes its filter as the last argument; a missing response fails like the API.
    gh.write_text(f'#!/bin/bash\njq "${{@: -1}}" "{response}"\n')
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
