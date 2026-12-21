"""Run summaries count explicit no-work outcomes without completing skipped steps."""

from omnigent.entities.session_journal import JournalEntry
from omnigent.server.workflows import _progress


def entry(position: int, kind: str, content: dict, step: str | None = None) -> JournalEntry:
    return JournalEntry(
        id=f"{position:032x}",
        conversation_id="a" * 32,
        position=position,
        created_at=position,
        kind=kind,
        step=step,
        scheduled_task_run_id=None,
        content=content,
    )


def test_no_work_skips_untouched_steps_without_counting_them_done() -> None:
    steps = [{"id": f"step{i}", "depends_on": [f"step{i - 1}"] if i else []} for i in range(14)]
    plan = entry(0, "plan", {"steps": steps, "graph_revision": "graph-0"})
    done = entry(1, "status", {"status": "done"}, "step0")
    no_work = entry(2, "status", {"status": "no_work", "graph_revision": "graph-0"}, "step1")
    result = _progress(plan, {"step0": done, "step1": no_work})
    assert (result.done, result.no_work, result.skipped, result.total) == (1, 1, 12, 14)
    changed = entry(3, "plan", {"steps": steps, "graph_revision": "graph-1"})
    assert _progress(changed, {"step0": done, "step1": no_work}).skipped == 0


def test_normal_completion_and_failure_counts_stay_distinct() -> None:
    steps = [{"id": "build", "depends_on": []}, {"id": "verify", "depends_on": ["build"]}]
    plan = entry(0, "plan", {"steps": steps, "graph_revision": "graph-0"})
    done = entry(1, "status", {"status": "done"}, "build")
    failed = entry(2, "status", {"status": "failed"}, "verify")
    result = _progress(plan, {"build": done, "verify": failed})
    assert (result.done, result.failed, result.no_work, result.skipped) == (1, 1, 0, 0)
