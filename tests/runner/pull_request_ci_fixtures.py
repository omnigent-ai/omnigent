"""One head's REST check answers beside the ``statusCheckRollup`` GraphQL gives the same head.

Written to GitHub's documented shapes for ``commits/<sha>/check-runs``, ``commits/<sha>/status``
and GraphQL's ``StatusState``, not recorded from GitHub. Each case names the base branch's
required checks and the GraphQL state, or ``None`` where GraphQL has no rollup. A case marked
``graphql_estimated`` is our reading of GitHub's docs, not an answer seen from GitHub.

The rerun cases (two runs of one name and app) and the duplicate-status case can't come from
the real endpoints, which already list the latest run per name and app and the latest status
per context; they only exercise the rollup's own latest-per-name rule.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def run(
    name: str,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
    started_at: str = "2026-01-01T00:00:00Z",
    run_id: int = 1,
    app: int = 15368,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "started_at": started_at,
        "app": {"id": app},
    }


def status(
    context: str, state: str, *, updated_at: str = "2026-01-01T00:00:00Z"
) -> dict[str, Any]:
    return {"id": 1, "context": context, "state": state, "updated_at": updated_at}


@dataclass(frozen=True)
class CiCase:
    name: str
    graphql: str | None
    check_runs: list[dict[str, Any]] = field(default_factory=list)
    statuses: list[dict[str, Any]] = field(default_factory=list)
    required: list[str] = field(default_factory=list)
    # The GraphQL state is an estimate from GitHub's docs, not one seen from GitHub.
    graphql_estimated: bool = False


CI_CASES: list[CiCase] = [
    CiCase("every run passes", "SUCCESS", [run("build"), run("test", run_id=2)]),
    CiCase(
        "neutral and skipped pass",
        "SUCCESS",
        [run("lint", conclusion="neutral"), run("deploy", conclusion="skipped", run_id=2)],
    ),
    CiCase("a failure fails", "FAILURE", [run("build"), run("test", conclusion="failure")]),
    *(
        CiCase(
            f"{conclusion} fails",
            "FAILURE",
            [run("build", conclusion=conclusion)],
            graphql_estimated=conclusion == "action_required",
        )
        for conclusion in ("timed_out", "cancelled", "action_required", "startup_failure")
    ),
    CiCase(
        "a running check is pending",
        "PENDING",
        [run("build"), run("test", status="in_progress", conclusion=None)],
    ),
    CiCase(
        "a queued check is pending", "PENDING", [run("test", status="queued", conclusion=None)]
    ),
    CiCase(
        "a stale check is pending",
        "PENDING",
        [run("test", conclusion="stale")],
        graphql_estimated=True,
    ),
    CiCase(
        "a rerun that passed replaces the failure",
        "SUCCESS",
        [
            run("test", conclusion="failure", started_at="2026-01-01T00:00:00Z", run_id=1),
            run("test", started_at="2026-01-01T00:05:00Z", run_id=2),
        ],
    ),
    CiCase(
        "a rerun started at the same time goes by id",
        "FAILURE",
        [run("test", run_id=1), run("test", conclusion="failure", run_id=2)],
    ),
    CiCase(
        "the same name from another app counts on its own",
        "FAILURE",
        [run("test", app=1), run("test", conclusion="failure", app=2, run_id=2)],
    ),
    CiCase(
        "a pending status keeps it pending",
        "PENDING",
        [run("build")],
        [status("ci/legacy", "pending")],
    ),
    CiCase("an error status fails", "ERROR", [run("build")], [status("ci/legacy", "error")]),
    CiCase(
        "a newer status replaces an older one",
        "SUCCESS",
        statuses=[
            status("ci/legacy", "failure", updated_at="2026-01-01T00:00:00Z"),
            status("ci/legacy", "success", updated_at="2026-01-01T00:05:00Z"),
        ],
    ),
    CiCase(
        "a required check that hasn't reported is expected",
        "EXPECTED",
        [run("build")],
        required=["build", "integration"],
    ),
    CiCase(
        "a status reports a required check",
        "SUCCESS",
        [run("build")],
        [status("integration", "success")],
        required=["integration"],
    ),
    CiCase(
        "a mix of runs and statuses passes",
        "SUCCESS",
        [run("build")],
        [status("ci/legacy", "success")],
    ),
    CiCase("nothing reported has no rollup", None),
]
