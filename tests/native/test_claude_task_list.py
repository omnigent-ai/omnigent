"""Claude Code's task hooks rebuilt as a session to-do list."""

from __future__ import annotations

from omnigent.native.claude_task_list import ClaudeTaskList


def _update(task_id: str, status: str) -> dict[str, object]:
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "TaskUpdate",
        "tool_input": {"taskId": task_id, "status": status},
    }


def test_a_task_updated_before_it_was_announced_joins_the_list_once_created() -> None:
    tasks = ClaudeTaskList()

    # Hooks run concurrently, so an update can arrive first; it publishes nothing.
    assert tasks.todos_from_hook(_update("1", "in_progress")) is None
    created = {"hook_event_name": "TaskCreated", "task_id": "1", "task_subject": "Fix it"}
    assert tasks.todos_from_hook(created) == [
        {"id": "1", "content": "Fix it", "status": "pending", "activeForm": "Fix it"}
    ]
    # A repeated announcement does not list the task twice.
    assert len(tasks.todos_from_hook(created) or []) == 1


def test_payloads_that_do_not_change_the_list_publish_nothing() -> None:
    tasks = ClaudeTaskList()

    assert tasks.todos_from_hook(None) is None
    assert tasks.todos_from_hook({"hook_event_name": "TaskCreated"}) is None
    assert tasks.todos_from_hook({"hook_event_name": "Stop", "task_id": "1"}) is None
    assert (
        tasks.todos_from_hook(
            {"hook_event_name": "PostToolUse", "tool_name": "TaskUpdate", "tool_input": {}}
        )
        is None
    )
    assert (
        tasks.todos_from_hook(
            {"hook_event_name": "PostToolUse", "tool_name": "TodoWrite", "tool_input": {}}
        )
        is None
    )
