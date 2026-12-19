"""Claude Code's task list, kept as a session to-do list for both Claude harnesses."""

from __future__ import annotations

from typing import Any

from omnigent.native.session_todos import CLAUDE_TODO_WRITE_TOOL, claude_todo_write_todos

# Claude Code's task tools, which replace TodoWrite unless CLAUDE_CODE_ENABLE_TASKS is off.
CLAUDE_TASK_TOOLS = ("TaskCreate", "TaskGet", "TaskUpdate", "TaskList")


class ClaudeTaskList:
    """
    Claude Code's native tasks in creation order.

    Fed by the ``TaskCreated``, ``TaskCompleted`` and ``PostToolUse``/``TaskUpdate``
    hooks; :meth:`todos` renders them as ``external_session_todos`` items.
    """

    def __init__(self) -> None:
        self._order: list[str] = []
        self._subjects: dict[str, str] = {}
        self._statuses: dict[str, str] = {}

    def created(self, task_id: str, subject: str | None) -> None:
        """
        Record a ``TaskCreated`` task as pending.

        :param task_id: Claude's task id, e.g. ``"1"``.
        :param subject: The task's subject, e.g. ``"Create folder 'abc'"``.
        """
        if task_id not in self._order:
            self._order.append(task_id)
        if subject is not None:
            self._subjects[task_id] = subject
        self._statuses[task_id] = "pending"

    def set_status(self, task_id: str, status: str) -> None:
        """
        Record a task's new status, e.g. ``"in_progress"`` or ``"completed"``.

        A task no ``TaskCreated`` announced stays out of :meth:`todos`.
        """
        self._statuses[task_id] = status

    def todos(self) -> list[dict[str, Any]] | None:
        """
        Return the tasks as to-do items, or ``None`` before any task was created.

        Task hooks carry no gerund form, so ``activeForm`` repeats the subject,
        which the web panel then shows once.
        """
        if not self._order:
            return None
        return [
            {
                # Claude's task id keeps a renamed task the same task.
                "id": task_id,
                "content": self._subjects.get(task_id, task_id),
                "status": self._statuses.get(task_id, "pending"),
                "activeForm": self._subjects.get(task_id, task_id),
            }
            for task_id in self._order
        ]

    def todos_from_hook(self, payload: object) -> list[dict[str, Any]] | None:
        """
        Apply one Claude Code hook payload and return the to-do list it produces.

        :param payload: A hook input, e.g. ``{"hook_event_name": "TaskCreated",
            "task_id": "1", "task_subject": "Fix the bug"}``.
        :returns: The full to-do list to publish, or ``None`` when the payload
            does not change it. A ``TodoWrite`` call returns its own list.
        """
        if not isinstance(payload, dict):
            return None
        event_name = payload.get("hook_event_name")
        if event_name == "PostToolUse":
            tool_input = payload.get("tool_input")
            if not isinstance(tool_input, dict):
                return None
            tool_name = payload.get("tool_name")
            if tool_name == CLAUDE_TODO_WRITE_TOOL:
                return claude_todo_write_todos(tool_input)
            if tool_name != "TaskUpdate":
                return None
            task_id = _text(tool_input.get("taskId"))
            status = _text(tool_input.get("status"))
            if task_id is None or status is None:
                return None
            self.set_status(task_id, status)
            return self.todos()
        task_id = _text(payload.get("task_id"))
        if task_id is None:
            return None
        if event_name == "TaskCreated":
            self.created(task_id, _text(payload.get("task_subject")))
        elif event_name == "TaskCompleted":
            self.set_status(task_id, "completed")
        else:
            return None
        return self.todos()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
