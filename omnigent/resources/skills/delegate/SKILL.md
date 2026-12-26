---
name: delegate
description: Hand work to separate Omnigent child sessions on any harness (for example a Codex agent from Claude Code or Pi), then collect their results. Use when a task splits into independent parts, needs another agent, model or harness, or your harness has no subagents of its own.
---

# Delegate to Omnigent child sessions

You can start other Omnigent agent sessions as children of this one. Each child
is a full session with its own harness, model, conversation and tools, and it
shows in this session's tree, where the user can open it and watch it work. A
child can run a different harness than yours: a Claude Code session can hand a
review to Codex, and a Pi session can start a Claude Code worker.

You need `sys_agent_list`, `sys_session_create`, `sys_session_send` and
`sys_read_inbox`. If one of them is missing, say which and do the work yourself.

## When to delegate

Delegate when the work benefits from a separate session:

- independent parts that can run in parallel, such as one child per module;
- a second opinion from another harness or model, such as a Codex review of a
  change you wrote;
- a long task the user may want to follow or continue on its own;
- work your harness has no subagents for.

Do the work yourself when it is small, when every step depends on the previous
one, or when you need the result in the next minute. For quick scoped reads
or searches, use your harness's built-in subagent tool if it has one; it is
faster and stays inside your context.

## 1. Pick an agent

Call `sys_agent_list`. It returns three lists:

- `builtins`: agents registered on the server, with `agent_id`, `name`,
  `description` and `harness`, for example `codex-native` or `claude-native`.
  Skip a row whose `available_on_host` is `false`; its `unavailable_reason`
  says why, for example a CLI that is not installed here.
- `session_agents`: agents bound to sessions you can see, each with an
  `agent_id` you can launch.
- `local_configs`: agent configs in your working directory, launched by
  `path`.

Choose by harness when the user names one ("ask Codex", "use Claude"), and
otherwise by the agent's description. Prefer a built-in agent; write a new
config only when none fits (see the `build-omnigent` skill). If the user asks
for a harness that no available agent runs, tell them instead of substituting
another one.

## 2. Create the child and give it the task

Call `sys_session_create` with:

- `agent_id` from the list (or `config_path` for a local config);
- a short `title` that names the task, such as `codex review: auth refactor`;
- `message`: the complete task. The child does not see your conversation, so
  include the goal, the files or branch to work on, constraints, and what to
  send back, for example "Reply with a list of findings, most severe first".
- optionally `model` or `reasoning_effort`, when the user asked for them.

A child runs on the same runner as this session by default. Tell it which files
it may change, and give parallel children separate files or branches so they do
not overwrite each other.

The call returns at once with the child's `conversation_id`, plus a `task_id`
when you passed a `message`; the child works in the background. To run several children in parallel, make several
`sys_session_create` calls in the same response. Tell the user which sessions
you started and what each one is doing.

## 3. Collect the results

When a child finishes its turn, Omnigent posts a notice into this session:
`[System: sub-agent <agent>/<title> finished (<status>) — results waiting in
inbox. Call sys_read_inbox to collect.]`. It starts a turn for you if you are
idle. Respond by calling `sys_read_inbox`, which returns each finished child's
final reply.

Do not poll in a loop while you wait. Continue other work or end your turn; the
notice wakes you. To check progress before then, use `sys_session_get_info`
for its status or `sys_session_get_history` for its recent messages.

Review each result before you rely on it. Verify claims that matter against
the code, and tell the user which child produced which finding.

## 4. Follow up, stop or close

- Send more work or a correction to a child with `sys_session_send`, passing
  its `session_id` and `args` with the message. The child keeps its history,
  and its reply arrives through `sys_read_inbox` again.
- Stop a running child with `sys_cancel_task`, passing the `task_id` from the
  create or send result.
- Close a child you no longer need with `sys_session_close`.

## Independent sessions

`sys_session_create` also takes `placement` values `same_host`, `host` and
`managed`, which start independent sessions instead of children. They do not
report back to you: you would have to read their history, and you can message
them only if you have `sys_session_message`. Use them only when the user asks for
a separate session that should outlive this one, such as work on another host or
in a new sandbox.
