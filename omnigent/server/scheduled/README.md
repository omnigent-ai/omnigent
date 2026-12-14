# Persistent task scheduling

Recurring schedules have a minimum interval of **10 minutes** on every execution
target and session mode, including a sandbox that starts a new session each run.
Use `FREQ=MINUTELY;INTERVAL=10` for a ten-minute schedule.

Scheduled tasks ("automations") run a saved prompt on a recurring schedule or on
demand. `PersistentTaskScheduler` keeps the schedule in the database, so every
occurrence runs once even with several server replicas, and an occurrence
interrupted by a crash is still resolved instead of staying in `starting` forever.

For what automations do from a user's point of view, with worked examples, see
[EXAMPLES.md](EXAMPLES.md).

The `automations_v2` feature flag turns this scheduler on. It is on by default;
with `OMNIGENT_FEATURES=-automations_v2` the server uses the older in-memory
timers ("legacy timers") instead.

Terms used below:

| Term | Meaning |
| --- | --- |
| Occurrence | One scheduled time of a task, or one Run now request. |
| Run | The database row recording one occurrence: `scheduled`, `starting`, `running`, `succeeded`, `failed`, or `skipped`. |
| Claim | The database write that turns an occurrence into a `starting` run. Only one server can claim an occurrence. |
| Startup | The work between the claim and handing the prompt to the agent. |
| Lease | A deadline on a `starting` run (`lease_expires_at`). The server doing the startup keeps renewing it. |
| Recovery | The background job that decides what happened to a run whose lease ran out. |
| Executor | The code that does the startup. The built-in one is `ClaimedRunExecutor`. |
| Host owner | The replica responsible for a host, chosen by `owned_hosts`. It claims and recovers that host's runs. |

## How a poll works

Every `poll_seconds`, each server does the following:

1. Starts a recovery pass in the background, unless one is still running.
2. Fills in a missing `next_run_at` for up to one page of tasks.
3. Finds active tasks that are due. For each page, it asks once which hosts it
   owns, and claims the owned tasks while it has startup capacity. A task whose
   [fire-stagger](#fire-stagger) offset has not elapsed stays due for a later
   poll.
4. Reads one page of pending Run now requests and claims the ones it owns.

The claim creates a `starting` run with a lease and, for a scheduled occurrence,
moves the task's `next_run_at` forward, in one transaction. If another replica already claimed the
occurrence, or the task was edited, paused or deleted after it was listed, the
claim does not apply and nothing starts.

After a claim, the scheduler calls the executor with `on_fire(task, lease)`. A
heartbeat renews the lease until the executor records `running`, `failed`, or
`skipped`. The lease only covers startup, not the whole agent turn.

```mermaid
flowchart TD
    A["Poll"] --> L["Start a recovery pass if none is running"]
    L --> M["Find expired startups this server owns"]
    M --> N["Ask on_expired what happened"]
    N --> O["Record the result, or check again later"]
    A --> B["Fill in missing next_run_at values"]
    B --> C["Find due tasks and pending Run now requests"]
    C --> D["Keep the ones whose host this server owns,<br/>while startup capacity remains"]
    D --> E["Claim, in one transaction: create a starting run<br/>with a lease, and move next_run_at (scheduled runs only)"]
    E --> F["Executor: on_fire(task, lease)"]
    E --> G["Heartbeat renews the lease"]
    F --> H["Executor records running, failed, or skipped"]
    H --> I["Heartbeat stops"]
    G --> J["Lease lost: stop local startup,<br/>leave the run for recovery"]
```

## When tasks run

- **Saved next time.** Creating a task, or changing its schedule, time zone, or
  state, recalculates `next_run_at`. Changing the prompt does not. A task without
  a saved `next_run_at` gets its next future occurrence on a later poll; one page
  of such tasks is filled in per poll, so one bad row does not block the rest.
- **Downtime.** An overdue task runs once, then moves to its next future time.
  Missed occurrences are not replayed. For example, an hourly task due at 9 AM
  runs once when the server comes back at 12:30 PM, then again at 1 PM.
- **Recurrence rules.** Intervals stay aligned to the task's creation time, and
  `COUNT` counts only occurrences after creation. An unknown time zone falls back
  to UTC.
- **Finished schedules.** When a schedule has no future occurrence left (its
  `UNTIL` or `COUNT` is used up), the task becomes `completed`. This happens on
  the final claim, on creation, or when a missing `next_run_at` is filled in.
  Changing the schedule or time zone, or resuming the task, reopens it if a future
  occurrence exists. Legacy timers never mark a task `completed`.
- **Bad schedules.** An invalid schedule pauses the task. A temporary error, or a
  schedule that takes too long to search, is left for a later poll.

## Run now

`POST /v1/scheduled-tasks/{id}/run` calls `run_now(task)`, which records a
`scheduled` run with its own `manual:<id>` trigger key. Its host ID is worked out
the same way as for a scheduled occurrence.

- The request starts nothing itself: the host's owner claims and starts it on a
  later poll, like every pending run.
- Each poll reads one page (`batch_size`) of pending requests, carrying on where
  the last poll stopped and wrapping at the end. Requests for other replicas'
  hosts therefore cost each poll at most one page.
- Once claimed, a Run now run gets the same executor, heartbeat, and recovery as
  a scheduled one.
- Run now also works on paused tasks, and never moves `next_run_at`. Each request
  is its own run and can overlap a scheduled run.
- Pausing a task cancels the requests still waiting: each is recorded `skipped`
  (`task_paused`) by the time the pause commits, so none starts, even if the task
  is resumed. Requests normally start at the next poll and wait in numbers only
  while dispatch is off or no server can start them. The pausing write skips up
  to a page (`_cleanup_batch_size`, 100) of each kind. If more are waiting, it is
  rolled back, separate writes skip them a page at a time under the task lock, and
  the pause is tried again. After three tries, or 20 of those writes that leave
  requests waiting (about 2,000 per kind), the pause fails with 409 and the task
  is not paused; the requests already skipped stay skipped, so pausing again
  carries on. A request made after the pause still starts the paused task. Those
  writes make the same guard, schedule snapshot and account checks as the pause,
  so a rejected pause skips nothing unless the task, something its guard reads or
  an account it checks changed after some of them ran. A server from before this change neither skips
  requests when it pauses a task nor checks for them.
- If the task is deleted before the claim, the run is recorded as `skipped`
  (`task_deleted`) and purged with the task. If the task's target changes first,
  the claim moves the run to the new host ID and leaves it for that host's owner.
- Once the request is recorded, the route returns 202; a later poll starts it. It
  returns 503 when the scheduler is not running.

## Retries

A task's `max_retries` retries a startup that failed before its prompt reached
the agent. The routes save `max_retries` above 0 only with the
`automation_retries` release feature, and then give an automation whose create
leaves it out `DEFAULT_SCHEDULED_TASK_RETRIES`; the scheduler follows whatever
is saved.

- **Recording.** The executor passes `retryable=True` to `lease.finish("failed")`
  only for an error code in `RETRYABLE_STARTUP_ERROR_CODES` and only when the
  prompt send never began. A failed dispatch into a continued session is also
  left out while that session's sandbox relaunch backs off
  (`ManagedLaunchTracker.unattended_backoff`), since a retry's wake would be
  refused too. Recovery's `on_expired` returns `unsent` instead of
  `failed` when it can show the prompt never left its executor; the scheduler
  records both as `failed` (`startup_expired`) and retries only `unsent`.
  `transition_starting_run` then records the retry in the same write: a
  `scheduled` run keyed `retry:<attempt>:<original key>`. Its `scheduled_at` is
  the failure time, or one second after the failed run's own if the startup
  failed within that second, so a retry always sorts after the run it retries.
- **Deferred starts.** With the `automation_deferred_starts` release feature, a
  startup whose runner launched but never connected while its host still
  reported it alive, as under a rate limit, fails with `rate_limited`. It never
  started, so it is deferred whatever `max_retries` allows, and deferred starts
  don't use up the task's retries: each try is due after a jittered step from
  `DEFERRED_START_STEPS_S` (30 s, 60, 120, 240, then 300), half to all of the
  step, and none is recorded `DEFERRED_START_DEADLINE_S` (30 minutes) after the
  occurrence was due, or once the task's next occurrence is due. A new-session
  run's deferred start stops the runner it launched, which never got the prompt,
  since the next try launches its own; a continued session keeps its runner. The
  scheduler starts a retry only when it is due. A scheduler from before deferred
  starts handles a deferred try as it handles any retry: it claims it on its next poll,
  then cancels it as `retry_cancelled` once it is past `max_retries`, or starts
  it. Either way the occurrence ends as it does today without the feature, and
  the claim keeps it from running twice, so the feature is safe while older
  schedulers still share the database. Off, such a startup fails
  `launch_failed` and its host isn't asked about the runner; a deferred try
  already waiting still starts.
- **Proof that a prompt was not sent.** A claim sets the run's `prompt_dispatch`
  to `not_started`. `StartupLease.begin_dispatch` sets it to `started` under the
  live lease, and the built-in executor calls it just before it sends the prompt
  to a runner or saves it for a sandbox's host to deliver. Recovery returns
  `unsent` only for a run still at `not_started` whose session, if it has one,
  shows no sign of the prompt. It does not read the session's harness or the
  task, which can both change after the claim, and a run claimed by a release
  that doesn't record the column (`NULL`) is `failed`. A sandbox launch is the
  one exception: its prompt is saved before the launch, so its proof is that the
  host never bound. A launch already marked failed on the session counts only
  when this server's own launch tracker shows it never bound, since a launch
  that fails after binding drops its host and leaves the same mark. A session
  that a failed move left with the mark ran before the move, so it doesn't count
  either. The tracker
  keeps one launch per session, so the executor marks the launch it begins with
  its run (`ManagedLaunch.scheduled_run_id`), and it and recovery go by that
  launch alone: a later launch of the session shows nothing about the run, and
  neither does the run's own once another has replaced it, since a binding is
  recorded on the session's current launch. An
  unbound launch this server has no record of, because another server ran it,
  this one restarted, or a later launch took its place, is `failed` once its
  dispatch began: its host may have bound and been dropped again, and an empty
  transcript proves nothing, since a prompt a native harness took may not be
  echoed yet. A prompt whose save for
  the sandbox failed is not retried, since the save may have landed. The
  executor goes by the launch it began in the same way
  when that launch fails or its registration wait runs out: it retries only a
  launch that has ended with its record still unbound. A launch that bound as
  the wait ran out, is still stopping, or succeeded may have delivered the
  prompt. Both the executor and recovery fail the saved
  prompt before they record a failure that can be retried, so a retry that
  continues the same session never finds it waiting.
- **When no retry is recorded.** Once `attempt` reaches `max_retries`; for a
  paused or timer task; once the task's `next_run_at` has come; when a
  scheduled occurrence due after the failed one already has a run that was not
  skipped, which happens when a startup outlasts the schedule's interval; and
  when the task already has a retry waiting. A retry row has its own date, so
  "after the failed one" is measured from the run it retries, found by its
  original key. The last rule keeps a task to one waiting retry.
- **Lookups.** `trigger_kind` repeats the key's prefix as a code, so the waiting
  retry is one seek of `ix_scheduled_task_runs_task_status` on status and kind,
  and the later occurrence one seek on status, kind and `scheduled_at`. Neither
  reads the task's other pending runs or its history.
- **Starting.** Retries are pending runs, so `_claim_pending` finds them like Run
  now requests and starts them on the next poll. A retry's host comes from its
  own key, so a new-session sandbox retry gets a new sandbox.
- **Dropping.** `update` and `pause_invalid_schedule` record the task's waiting
  retry as `skipped` in the same write when they pause the task (`task_paused`)
  or leave `max_retries` below the retry's attempt (`retry_cancelled`). A retry
  that is ruled out therefore never stays pending, and undoing the edit doesn't
  bring it back. `claim_pending_run` checks both again before it starts one.
- **Superseding.** Recording a due occurrence, whether it is claimed,
  [skipped or queued](#overlap-mode), records the task's waiting retry as
  `skipped` (`retry_superseded`). A retry claimed once that occurrence is due is
  superseded too: a sandbox occurrence and its retry have different hosts, so
  another replica may record the occurrence only afterwards. Starting a queued
  occurrence supersedes a waiting retry as well.
- **Latest run.** `list_latest_run_status_for_tasks` and `list_inbox_failures`
  pass over a `skipped` retry, so the failure it would have retried stays the
  task's latest run. A skipped retry is dated after the run it would have
  retried, and runs dated in the same second sort by ID, so nothing bounds how
  many of them are newer than that run, and the lookups don't read back
  through them. When a task's newest run is one, they seek
  `ix_scheduled_task_runs_task_status` once per other status and kind for the
  newest run of each, and take the newest of those. A retry sorts above the run
  it retries, so that run's failure is not the task's latest run while its
  retry waits or runs.

A database scheduler from before this release starts a pending retry like a Run
now request, even once the task's next occurrence is due. Keep
`automation_retries` off until every scheduler polling the database has this
release. Before rolling back to one, turn the feature off and set `max_retries`
to 0 on every task that has it: that drops its waiting retry in the same write,
so no pending retry is left for the older scheduler.

## Overlap mode

A task's `overlap_mode` decides what a due occurrence does while the previous
run is still going. The routes save a mode other than `allow` only with the
`automation_overlap_mode` release feature; the scheduler follows whatever is
saved.

- **The check.** Before claiming a due occurrence of an automation whose mode
  is `skip` or `queue`, the scheduler asks the store's `has_unfinished_run`. The
  previous run is still going when it finds a `starting` or `running` run (a
  `running` one that began `STALE_RUN_MAX_AGE_SECONDS` ago or earlier is stale)
  or a waiting Run now request. Failing that, for a task that continues a
  session, the scheduler asks its `session_busy` callback
  (`build_session_busy`), which says whether the session shows a turn in
  progress or waits on an approval or a question. The session part has no age
  limit. A waiting retry and a queued occurrence don't count. The check applies
  with a custom `on_fire` hook too.
- **Skipping.** `skip_overlapping_occurrence` advances `next_run_at` and records
  the occurrence as a `skipped` run with `previous_run_active`. It shares
  `_record_due_occurrence` with `claim_scheduled_run`, so it makes the same
  snapshot check and supersedes a waiting retry the same way. That retry is not
  brought back, so the occurrence that failed is not run again.
- **A run that ends during the check.** When a run was what kept the task busy,
  the skip checks `has_unfinished_run` again under the task lock and records
  nothing if the run has ended; the next poll then starts the occurrence. A
  startup failure takes the same lock to decide its retry, so the two can't
  interleave into a failed run with no retry and a skipped occurrence. The
  session check is not repeated under the lock: a session that stops being busy
  between the check and the write still skips the occurrence.
- **A run that starts during the check.** When the check finds nothing going,
  the scheduler passes `running_since` to `claim_scheduled_run`, which asks
  `has_unfinished_run` again under the task lock. A run may have started since:
  another replica that read the clock before the occurrence came due can still
  claim the task's waiting retry. The claim then records nothing and leaves the
  occurrence due. The next poll decides again: it skips or queues the
  occurrence while that run is going, and starts it otherwise. Claiming first
  works the other way round: the claim supersedes the waiting retry, so it
  can't start. The scheduler passes `running_since` only in this case, so a
  store asked to claim for any other task never sees the argument.
- **Queuing.** With `queue`, `queue_overlapping_occurrence` makes the same write
  but records the occurrence as a pending `scheduled` run under its own
  `schedule:<time>` key, or as `skipped` (`queue_full`) if the task already has
  one queued, which it reads under the task lock. A due occurrence of a task
  with one queued is deferred the same way even when the previous run has
  finished, so the queued one starts first.
- **Starting a queued run.** `_claim_pending` finds a queued run like a Run now
  request. On the replica that owns its host it reads the task (`get_run_task`)
  and asks the same check, and leaves the run pending while the task still
  queues and its previous run is going. Pausing a task records its queued run as
  `skipped` (`task_paused`) in the same write, as it does a waiting retry, so
  resuming doesn't bring it back. A deleted task's queued run isn't held back
  either: `claim_pending_run` records it as `skipped` (`task_deleted`). Moving
  a task to `skip` records its queued run as `skipped` (`previous_run_active`)
  in the same write, as `skip` would have recorded the occurrence when it came
  due. Moving it to `allow` starts the queued run at the next poll; if the
  task moves on to `skip` before that, the run is recorded as `skipped` the
  same way.
- **What the claim checks again.** The scheduler passes the task it read to
  `claim_pending_run`. Under the task lock, the claim leaves the run pending if
  the task has changed since, or if it still queues and `has_unfinished_run`
  holds. So an edit, or a retry started by another replica, between the check
  and the claim can't start a queued run beside its previous one; the next poll
  decides again. Claiming a queued run supersedes a waiting retry,
  whatever `max_retries` is, as claiming a due occurrence does.
- **Polling cost.** A queued run stays on the page of pending runs that Run now
  requests share, and costs the replica that owns its host a task read and the
  check on every poll. `_claim_pending` reads one page (100 runs) per poll, so
  with more queued runs than that waiting, a Run now request can take several
  polls to be reached.
- **What never checks.** Run now, retries, timers, reminders and trigger
  automations. Under `skip`, the last occurrence of a schedule that ends is
  claimed without the check, since skipping it would complete the task without
  running it; under `queue` it is queued and starts after the task is
  `completed`, or is `skipped` (`queue_full`) when one is already queued, which
  then runs last. A failed check claims the occurrence, or starts the queued
  run.

`has_unfinished_run` makes four seeks of `ix_scheduled_task_runs_task_status`,
each stopping at its limit: a `starting` run, a waiting Run now request (status
and `trigger_kind`), a request saved before `trigger_kind` (status, and no
kind), and up to 20 `running` runs, whose age it checks in code.
Twenty stale `running` runs could hide a newer one behind them, so the check
can't tell. It fails that page under the task lock, as the stale-run backstop
does on a read of the run history, and answers "unfinished" until a later poll
can tell. The skip and a queued run's start do the same and change nothing else
for such a page, so stale runs delay an occurrence by a few polls and never
skip it. The queued-run lookup is one seek on status and `trigger_kind`.

A database scheduler from before overlap modes doesn't read the mode and
starts every occurrence. One that has `skip` but not `queue` reads a `queue`
task as `allow`, so it starts every occurrence too; it also starts a queued run
at once, like a Run now request. The routes save `queue` only with the
`automation_overlap_queue` release feature, on top of
`automation_overlap_mode`. Keep each feature off until every scheduler
polling the database has the release that follows it. Before rolling back to
one without `queue`, turn the feature off and move every `queue` task to
`skip`, or pause it: either skips its queued run in the same write. Moving it
to `allow` instead leaves the queued run to start on a following poll, so wait
until the task has none left before the older scheduler starts.

## Startup leases

Only the server doing a startup renews its lease. If a renewal fails, it keeps
retrying while the last confirmed lease is still valid. Once the lease expires,
the store rejects that server's writes, and the server stops its local startup
work. Becoming a host's new owner does not let another server renew the lease.

Rules for executors and callers:

- The executor must await its startup work and respect cancellation.
- `start()` and `stop()` must be called one at a time, awaiting each. Stopping
  cancels local startups and stops polling until the scheduler is started again.
- A database call already running in a worker thread can still commit after a
  stop or cancellation. A claim may then be left for recovery, or a renewal may
  push recovery back to its new deadline.
- Lease writes for a run happen one at a time, and each finishes updating the
  local copy of the run even if its caller was cancelled. Writes still waiting
  their turn are cancelled without touching the database.
- An executor error after `running` was recorded does not send the run back to
  recovery. Error logs include the last run status this server recorded.
  Unexpected write failures are logged even if the caller was cancelled; an
  expected lease loss does not log an extra traceback.

Creating the scheduler switches its store to persistent mode. Do this before
serving requests, based on the app's scheduler mode. Stopping the scheduler does
not switch the store back.

## Recovering an interrupted startup

A lease running out does not prove the server died, or that the prompt was never
sent. Recovery therefore runs separately from polling and looks at the evidence
before deciding:

1. It finds `starting` runs whose lease has expired.
2. It keeps the ones whose host this server owns.
3. It cancels any local startup still running for the run.
4. It asks `on_expired(run)` what happened, and records the answer.

Recovery never sends the prompt again.

Each server runs one recovery pass at a time:

- A pass inspects at most `batch_size` expired runs, then removes one page of
  leftover history for deleted tasks. The next pass carries on from there.
- A scan keeps the expiry cutoff it started with until it reaches the end. It then
  starts over, which picks up newly expired leases and revisits runs it could not
  decide.
- Slow recovery does not delay new runs, and deleted-task cleanup gets a turn
  between recovery pages.

Deleting a task hides it and stops new runs at once. Its unfinished claimed runs
stay until their result or cleanup is recorded. If cleanup for one deleted task
fails, it is logged and skipped until the next scan, so other tasks still get
cleaned up.

On shutdown, the server cancels its local startups and recovery work and waits for
them. Unfinished runs stay in the database for a later recovery pass.

## The built-in executor

`ClaimedRunExecutor` in [fire.py](fire.py) runs the same steps as a legacy fire,
but records each one on the claimed run instead of inserting a new run:

1. **Check.** The owner still exists, the target is supported, and for a connected
   host, the host is online on this server.
2. **Create the session.** It renews the lease first, then attaches the session to
   the run right away, so recovery can find it.
3. **Grant the owner** access to the session.
4. **Launch.** It renews the lease again, then:
   - **Connected host:** starts a runner on the host, waits up to 30 seconds for
     it to connect, sends the prompt, and records `running`.
   - **Managed sandbox:** saves the prompt in the session, then starts a sandbox
     under the run's `host_id`, so the sandbox connects to the replica that owns
     that ID. It records `running` once the session stores the sandbox's host;
     until then, no other replica can finish the launch or deliver the prompt.
     The server holding the sandbox's connection then delivers the saved prompt.
     A sandbox that has not connected within 12 minutes is abandoned: the saved
     prompt fails, the launch is cancelled, the sandbox is torn down, and the run
     fails with `sandbox_registration_timeout`.

A task that continues a session replaces steps 2 to 4 once it has a
`session_id`: it checks the session, wakes its runner the way a user message
would, and sends the prompt, also while the session is busy with an earlier turn.
It records `succeeded` once the prompt is delivered, without waiting for the turn.
Trigger automations are the exception. A trigger automation is such a task whose
prompt starts with the opening sentence of a Jira, Slack, GitHub, Linear, PagerDuty or
Google Calendar trigger template, the same check the web form uses. The database scheduler
checks a trigger again after each poll's interval (`TRIGGER_POLL_SECONDS`, two minutes by
default; see [Trigger polling settings](#trigger-polling-settings)) instead of on its saved schedule, though never past the schedule's next
occurrence: a schedule that ends (`COUNT` or `UNTIL`) still ends the trigger,
and its last occurrence is sent even while the session is busy. It also
configures the store so that a trigger
that is created or resumed, or edited into a trigger, is first checked two
minutes later; after an upgrade, an existing trigger switches over at its next
saved poll. Before claiming a poll, the scheduler asks the check built by
`build_busy_until` when the session can be polled. A session that shows as
running (a turn in progress, or waiting on an approval or question) is checked
again two minutes later. An idle one is polled once it has been quiet for two
minutes after its last change (`updated_at`), since an agent can pause between
steps. Either way, a poll goes out once the latest run went out (`fired_at`) ten
minutes ago, so a stale status cannot stall the trigger. A skip only moves
`next_run_at` to the next check: it writes no run row and logs
`scheduled_run_skipped_busy`. The
status is read from session activity, which needs no caller access check, so the
poll does not act as the owner. A failed check sends the prompt. Other continued
tasks, legacy timers and a scheduler with a custom `on_fire` hook (it has no busy
check) follow the saved schedule, and so does Run now. Of these, only an
automation whose [overlap mode](#overlap-mode) is `skip` skips an occurrence.

With the `trigger_mcp_check` feature on (default off), a due trigger poll of an eligible
source (a registered adapter, a session, and a poll recorded within the last hour) first
asks the session's runner for one coarse search. Checks run each time a trigger's poll
comes due — after a skip or a normal poll that is every `TRIGGER_POLL_SECONDS` (two
minutes by default), on the saved schedule otherwise. Per eligible poll the cost is the
admission reads the fire itself takes (a projected conversation read of the routing,
admission and trigger labels, the agent read admission performs, and the
owner-registration and host-placement reads the candidate pass and routing already
make; the same projected read carries the accepted label the no-anchor window
uses, so anchoring adds no read), one `tools/list` to
the runner for the session's own tools and,
only when that listing serves no usable search tool, a second `tools/list` for the MCP
servers the session's harness itself is configured with; then at most five `tools/call`s
(one per scope entry, when a source has no cross-scope search), and at most one label
write per check. The runner is read, never woken, and every reply is size-bounded: a listing over
`TRIGGER_CHECK_MAX_TOOLS` tools or a reply over `TRIGGER_CHECK_RESPONSE_MAX_BYTES` is
treated as no answer and the poll is sent. On the runner, a harness-side check opens at
most eight matching source servers for one source — a larger resolution is declined whole,
so subprocess growth cannot be proportional to configuration size. Every harness
connection is request-scoped: the check's listing opens the matching servers, and its
calls open them again, and each closes — its stdio child reaped — before the route
returns, on errors, timeouts and cancellation too. Nothing persists between checks:
turning the feature off leaves no connection, subprocess or background task behind,
and each check pays for the starts it uses.
A deployment's hook may also set a per-trigger check cadence, `check_seconds` (clamped
to 30 through 600): while the trigger's checks can run at all, its next due time is that
cadence after its last check or poll, so nothing-new checks can skip more often than the
base interval. An undecided check never speeds full polls: it sends one only once the
base interval has passed since the last actual poll, and otherwise just waits for the
next check. The safety net still forces a poll at `check_max_skip_seconds`, which is
never shorter than the base interval. With the feature off, or no cadence set, the
schedule is exactly what it is without this feature, and the hook is not called.
A check runs in the background and defers its
poll, so a slow runner holds up no other task; at most 8 checks are awaited at once per
server process, and a poll beyond that is sent without a check. A check that times out is
abandoned rather than awaited, so a search it already sent may still run on the runner
after the poll goes out; the bound counts only awaited checks. Checks run only for the
built-in GitHub, Jira, Slack and Linear adapters (`trigger_check_adapters.py`) and for
adapters a deployment registers with `register_trigger_check_adapter`. The search-based
adapters search the trigger's scope and a time window and ignore its conditions. A Slack
or Linear check makes one call per scope entry, up to five. Sources with no check: Slack
events other than `posted` (direct and group messages), Slack scope entries that are
neither a channel ID nor a channel name (user and DM IDs, names with uppercase letters or
spaces), and PagerDuty and Google Calendar, which have no adapter yet.

The harness listing reaches only the session's own harness and its layers: the runner
resolves the session's effective harness (a routed session runs the harness the server
pinned) and its working directory, reads that harness's user-level and project
configuration, and applies the same MCP inheritance and saved-disable decisions its
launches apply. The runner's own discovery is bounded too: the process-tree walk
that finds a native Claude session's CLI is capped by an aggregate node and
thread budget and declines whenever the budget runs out mid-walk — a partially
walked tree never certifies a candidate, since another may sit behind an
unread thread — so a pathological tree cannot hold the runner — against the same canonical `plugin:<plugin>:<server>` identities for
plugin servers. A server excluded by those settings is never started; a server of another
harness never is either, and the session's project settings gate its plugins the same
way its launches do. A plugin layer an enabled plugin's installation cannot resolve, or
a managed-plugin registry that exists but cannot be read into its shape, refuses the
whole listing — an omitted plugin could hold any server, so a surviving match's
complete empty answer must not certify "nothing new" — while the host inventory UI
keeps its best-effort behaviour. A native Codex session reads the servers its launch materialized
into its private per-session `CODEX_HOME` (user and profile entries, minus the relay),
and its discovery resolves the servers with the filtered runner environment only when
the session's app-server is the plain Codex binary: a configured app-server command —
a wrapper that can swap a credential variable — runs the session with an environment
the resolution cannot reproduce, so the discovery declines rather than search with
credentials the session never used. A
Codex session declines whenever that home cannot be resolved — no home yet, an unreadable
config, any other applicable Codex layer (system, trusted project, managed) defining MCP
entries at all, even one the private table also names, or a non-native Codex executor
whose home the runner cannot attribute. Cursor and Pi sessions always decline: their
session configuration is merged or session-owned state this inventory cannot see, and so
does any harness whose configuration the runner cannot resolve, so those polls are sent
as before rather than skipped on partial knowledge.

The harness listing is only asked for when the session's own listing genuinely lacks the
source's tool: an adapter declares the bare tool names it may search with, and a session
listing that holds one of them — even ambiguously, twice — or an adapter that declares
none never triggers the harness fallback, so its poll is sent instead.

A check makes its calls one after another, and the answer is the union of its calls'
keys: it is complete only if every call is, and a failed or unreadable call makes the
whole check inconclusive with nothing recorded. Every adapter validates its reply with
one shared bound — no more keys than the page its call asked for, than
`TRIGGER_CHECK_MAX_RECORDS` records, or than `TRIGGER_CHECK_MAX_RESULT_BYTES` of UTF-8
key bytes — so a count claiming completeness cannot certify a truncated view of a
larger page, and the on-loop work that follows (combination, hashing, label
arithmetic) stays bounded by `TRIGGER_CHECK_MAX_COMBINED_KEYS` whatever the replies
claimed. Calls beyond five, or a combined result with more keys than the label holds,
send the poll without recording state.

Only a complete result whose every item was already reported skips the poll. Items are keyed by
their URL or key. For update-based events (GitHub `review`, Jira `assigned`) the key also carries
the item's update time, so a second request or reassignment is new. Any other outcome sends the
poll, and so does each of these: an incomplete result, an item without a usable key, a count
that contradicts its items, no adapter, no live runner, a missing tool, an error, or no answer
within 20 seconds. The GitHub adapter checks the issue, pull request and review-request events.
The `any` event is polled normally, because one search cannot cover issues and pull requests.
A tool name that the session lists more than once (for example two servers offering `search_issues`) declines the check, and a pull request event whose pull request tool is listed twice declines rather than falling back to issue search. A check runs in its task's workspace, and a pending check is discarded when the trigger's manager session changes.

Every stored value starts with a fingerprint of the trigger's source, event, scope and scope
operator. A value written for another configuration is ignored, and a pending check started for
one is discarded when the trigger is edited. Three labels on the manager session hold each
trigger's state. Their names end with the first 16 hex characters of the SHA-256 of the
trigger's task ID (`omnigent.trigger_check.since.<digest>`,
`omnigent.trigger_check.seen.<digest>`, `omnigent.trigger_check.accepted.<digest>`), so triggers
that share one manager and scope keep separate windows and do not skip on each other's answers.
Each trigger adds these labels to the manager, and a label keeps its name when the trigger is
edited:

- `omnigent.trigger_check.since.<digest>`: `<fingerprint> <ISO 8601 UTC>`, the time of the last
  "nothing new" answer.
- `omnigent.trigger_check.seen.<digest>`: `<fingerprint> <ISO 8601 UTC> <polls needed>
  <acceptance base> <searched-from> <hash>...` — the time of the last check that sent a poll,
  how many accepted polls cover its keys (one poll handles at most 10), the acceptance count
  that check measured from, the lower bound that check's search actually started at, then the
  first 10 hex characters of the SHA-256 of each key it reported. The hashes that fit the
  256-character cap decide how many keys one label can hold. A window with more than that
  — or an incomplete page, whose total is unknown — leaves an unresolved marker instead: no
  hashes, and the searched-from bound. An over-capacity marker carries the same per-poll
  debt a recorded answer would (one poll per ten items) and resolves once that many
  accepted polls are counted. An incomplete marker carries no debt at all — no guessed poll
  count proves coverage of an unknown remainder — and resolves only through evidence about
  the window from its bound: a complete recordable answer replaces it with ordinary debt,
  and a complete empty answer over that window proves nothing exists since the bound and may
  skip. The incomplete marker is retried at most once per safety-net window — a transient
  blip such as a source's index lag recovers on that one retry — and while it stands within
  a window the check sends its poll with no source search at all. While either marker stands
  the window is clamped to the searched-from bound — never
  to the task's run time, which a refused or failed fire also advances — and no answer may
  skip. Without check labels the window reaches back to the start of the most recent run
  whose prompt the runner accepted; a failed or refused run is not such evidence, and with
  no accepted run there is no trustworthy window and the check polls. A state without a
  recorded bound holds no trustworthy window: the check polls instead of searching.
- `omnigent.trigger_check.accepted.<digest>`: `<fingerprint> <run id> <start> <count>`, the run
  whose prompt the runner last accepted for this configuration and how many accepted polls of it
  have been counted. It is written only while the task's checks run and either a seen state's
  debt is outstanding or no trustworthy window anchor exists yet, so an ordinary poll after the
  anchor stands adds no write, and the first accepted poll after enabling establishes one.
  One scheduler runs a trigger's checks one at a time, and the acceptance write happens only
  for a run this server claimed, so in ordinary operation no two checks of one trigger
  interleave; every label carries the trigger's fingerprint, so a rebound or replaced manager
  never inherits another configuration's answers.

The search window starts at the later of the since time and a valid seen time, less a 5-minute
overlap, the same overlap the manager's own search uses, so an item indexed a few minutes late is
still inside the next window. A seen time is valid only when a run whose prompt the runner
accepted — one that delivered it into the session, or is still running it — is recorded after
it, so a deferred, busy-skipped, refused or failed send never hides an item: the next check
re-answers "new" and the poll is sent again. Without a valid time the window reaches back to
the start of the most recent accepted poll — the accepted label, written only while the
task's checks were enabled, and also written on the first accepted poll after enabling when
no anchor stands — so a longer safety-net setting cannot let an empty answer certify a gap
that went unsearched, and a refused prompt recorded `succeeded` while checks were off never
anchors the window. `last_run_at` is not an anchor at all, since failed and refused runs
also stamp it. A poll is sent once
the safety-net window (one hour by default, configurable up to 24 hours) has passed since
`last_run_at`, whatever the check says.
An incomplete result never advances the since cursor: the poll is sent and the window does
not move, so older items the search did not return stay inside the next window. It can
persist an unresolved marker — the bound it searched from, with no debt a poll count
covers — which holds the window there until a complete answer about that window resolves
it; the text above describes the covered states, and an incomplete result keeps none of
them. The manager handles at most 10
sessions per run, so a complete check with more than 10 unseen items sends its poll and records
the whole burst as debt — every key the label can hold, with as many accepted polls as covering
them needs. Until that many accepted polls are counted the keys stay unhandled, the next check
still answers "new" — no answer, empty or not, may skip its poll — and the window is clamped to
the bound the finding search covered. A poll that handles
fewer items than it was sent (for example, after a refused call) is retried at the hourly safety
net. A check that declines this way is observable as an inconclusive debug event carrying
the reason `incomplete_marker`, one per check. Coverage is re-established three ways: a
complete answer from the marker's bound — empty resolves the marker, recordable turns it
into counted debt — on the once-per-safety-net-window retry, or a trigger edit, whose new
configuration ignores the old marker and establishes its own evidence. An incomplete
page is retried at most once per safety-net window, searching from the
marker's bound: a transient incompleteness — a source's index lag, a pagination blip —
recovers when that one retry answers complete, by the rules above, while a window that
genuinely holds more than a page keeps polling at one search per window instead of paying
for discovery and a search on every interval. An incomplete retry refreshes the marker's
clock, so the next window — not the next interval — holds the next retry.

The coverage labels' provenance is the server-first rollout: every server replica
must run a version that rejects client writes to these three namespaces — labels
patches and create-time stripping both do — before the feature is enabled, because
only servers write them. Hosts and runners may lag; that is already handled. A label
written by an older server before the rollout is the one residual risk: it is
client-reachable, unauthenticated, and bounded by the safety-net poll. Enable
`trigger_mcp_check` only after every server replica runs this version. Before enabling it
for the first time, after that upgrade, check that no such label exists:
`SELECT count(*) FROM conversation_labels WHERE substr(key, 1, 23) = 'omnigent.trigger_check.'`
should return zero, since only an enabled check writes them. Any row it finds came from a
client and can be deleted.

The check loads the manager with the labels the continued-session rules read (a fixed set, listed
beside `check_continued_session` in `fire.py`; repository labels up to 64, and more is refused),
so it refuses exactly what a fire would refuse. The check acts with the owner's identity, under the same rules a continued fire applies. Before
any runner or source access, it refuses an owner whose registration is gone, a fire identity that
has been revoked, a factory-managed trigger (whose gate prepares the manager and so only a fire
runs), and a manager session the owner may no longer continue. A refusal is inconclusive with
reason `not_authorized`: the poll is sent normally, which records the failure a fire would record.
The owner's authority is entered from the same helper the claimed fire uses.

Provider compatibility: the GitHub adapter was verified against the official GitHub MCP server
v2.3.0. Its `search_issues` and `search_pull_requests` tools take `query` and `perPage`; their
results carry `total_count`, `incomplete_results`, and `items[].html_url`, `node_id`, and
`updated_at`; and `search_issues` with `is:pr` returns pull requests. The Jira adapter uses the
vendor MCP server's published tool name, `searchJiraIssuesUsingJql`. It has not been verified
against a live server. It declines whenever the listed schema has a required argument it cannot
fill, or the result is not the expected shape.

Slack: verified against Slack's MCP server. The adapter uses `slack_search_public_and_private` once
per channel, with `filters` set to `in:<#ID>` (or `in:#name` for a channel name, one leading `#`
allowed), `after` (the window start as whole Unix seconds, rounded down), and `sort` `timestamp`,
`sort_dir` `desc`, `limit` 20, `response_format` `detailed`, `include_context` false, `include_bots`
true and `natural_language_query` `""`. Each optional argument is sent only when the schema declares
it. Search covers channel messages and thread replies, so a reply in a followed thread is an ordinary
new item. The result is one JSON text block with `results` and `pagination_info`. With no matches,
`results` is `No results found.` under the `# Search Results for:` header. Otherwise a
`## Messages (N results)` line is followed by N `### Result i of N` blocks, each with a
`Channel: #<name> (ID: <id>)` line and a `Message_ts: <seconds>.<micros>` line, with quoted content
on `> ` lines that never count as fields. A block's channel must match the planned channel (ID
scopes) or name (name scopes), and a result that does not account for every block is unknown.
`pagination_info` of "End of results - No more pages available." is complete; "For the next page of
results use cursor `<cursor>`" is not. Any other wording is unknown. Search indexing measured within
about 15 to 30 seconds in two samples, well under the 5-minute overlap; the hourly safety net bounds a
slower index. `include_bots` is on, so the automation's own replies can cause one extra poll. A
channel with more than 20 messages (replies included) in one window is polled normally.

Linear: verified against Linear's hosted MCP server. The adapter uses `list_issues` with `team`
(a team key such as `ENG`), `createdAt` (the window start in ISO 8601 UTC), and, when the schema
declares them, `orderBy`, `limit` and `fields`. The result is JSON with `issues` and `hasNextPage`.
An empty window is `{"issues": [], "hasNextPage": false}`. An unknown team key is not an error: it
reads as an empty result, the same as the manager's own search would see it.

The check has one 20-second deadline that covers identity entry, the check itself, and identity exit. A
stall at any of those ends as `timeout` and the poll is sent on that pass. An identity exit that
ignores cancellation is abandoned, cancelled again when the scheduler stops. As a backstop, a
scheduler cancels any check still pending 30 seconds after it started, and sends the poll.

Each check that ends without a definite answer logs `scheduled_trigger_check_inconclusive` with a
`reason`: `disabled`, `no_runner`, `tools_unavailable`, `adapter_declined`, `call_failed`,
`result_unknown`, `timeout`, `error`, `not_authorized` or `concurrency_limit`. The poll is sent in each case. A
skipped check logs `scheduled_run_skipped_trigger_check` and records no run. With the feature off,
or with no adapter, polls are unchanged.
If the replica stops before recording, recovery finds no session on the run and
records `failed`; it never resends. A first run of such a task records its
session on the task once the session exists and its owner is granted, so a run
never finds a recorded session it cannot continue. Of two first runs, the one that records
second deletes its unused session and sends its prompt into the recorded session
through the normal continuation path. Each run keeps its own prompt and run record.
Sandbox tasks accept an optional repository URL in `workspace`, validated with
the same repository grammar as a new sandbox session. The selected repository is
passed to sandbox launch and recorded in the session's repository labels for
relaunch. `host_id` remains forbidden. The API advertises this support as
`scheduled_task_sandbox_workspaces`; older servers reject sandbox workspaces.
Selecting Provider default clears a repository pin with `workspace: null`.
Edits also clear legacy directory pins without resetting an unchanged continued
session, since those pins already use the provider default.
Switching execution targets clears the old workspace unless the request supplies
a replacement, since connected-host paths and repository URLs are different inputs.

A sandbox task's first run starts its sandbox under the task's host ID. If that
host already exists, left by a reset session, the new session joins it in that
session's workspace, or replaces its sandbox when that session is unknown or
the selected repository changed.

Known failures record `failed` with the same `error_code` as legacy fires, such as
`host_offline` or `launch_failed`. A managed launch records where it failed instead:
`sandbox_create_failed` before the host connects, or `runner_start_failed` after.
An unsupported target records `skipped`.

Like legacy fires, it stamps `last_run_at` and `last_run_conversation_id` on the
task. Both paths create sessions with the same helper, so per-task settings such as
the model override apply to both.

### Acting as the owner

The executor runs under the owner's account and host-owner scopes, like legacy
fires. If `fire_identity` is set, it enters that first:

| When entering the identity… | Result |
| --- | --- |
| Raises `FireIdentityRevoked` | The run fails with `reauthorization_required`, no session is created, and an active task is paused with its run history, so a removed owner's task stops failing at every occurrence. A task completed, paused or re-authorized since the claim keeps its state. The pause skips the task's waiting Run now requests; a later Run now fails the same way. If the owner was deleted, the task is disabled with `owner_deleted` instead. |
| Raises any other error | Treated as temporary: the run fails with `owner_identity_unavailable`, and the next occurrence tries again. A one-time (`COUNT=1`) task has no next occurrence, so its error says to set it again. |

Recovery enters the same identity before inspecting a session. A temporary error
leaves the run for a later pass. `FireIdentityRevoked` records `failed` without
inspecting or cleaning up, so a sandbox is left to the provider's lifetime cap.

Work a fire starts in the background, such as the sandbox launch, copies the
identity's context variables and can outlive the fire. The identity's `__aexit__`
must not revoke credentials that work still uses.

### Recovery evidence

The built-in recovery decides from the saved session, as shown in
[How recovery decides](#how-recovery-decides). A few rules keep it from guessing
wrong:

- A run counts as a managed sandbox run when its `host_id` is the sandbox ID
  derived from its task and trigger key, or, for a task that continues a
  session, from its task alone. This uses the run, not the task's current
  target, which may have been edited since the claim.
- An `idle` session alone does not mean the turn finished: a session can be idle
  with its prompt saved but never run. Runner bookkeeping such as `resource_event`
  items does not count as evidence either.
- Recovery never tears down a continue task's sandbox: other sessions of the task,
  such as one started after a reset, may be using it, and the task's next run
  reuses it. The provider's lifetime cap still applies.
- Teardown only applies to server-managed sandbox hosts, and is safe to repeat, so
  two replicas can recover the same run.

## Event triggers

A task with a `trigger_config` runs on events. No column holds the trigger: the
store keeps it as the stored prompt's first line,
`<!-- omnigent-event-trigger v1 {json} -->`, with `<` and `>` escaped, and splits
it off when it reads a task (`split_event_trigger`), so a task's `prompt` is what
the agent receives and its `trigger_config` is the trigger. A prompt edit keeps
the trigger; `trigger_config: null` removes it. The JSON names a `provider`; each
provider validates its own shape, and its encoded size is capped at 12,000
characters (a larger one is a 400). The task keeps an `rrule`
(`EVENT_TRIGGER_RULE`, weekly): this server computes its next run as usual but
passes over each due occurrence without a run (`skip_scheduled_occurrence`), and
legacy timers never arm it.

Finding a workspace's event-triggered tasks reads its tasks in primary-key pages
of 500 (`list_event_triggered_tasks`) and keeps the active ones whose prompt
carries a trigger for the provider, since nothing indexed marks them. Each
replica does this once per workspace when its 15-second cache expires and an
event arrives, so the cost grows with the workspace's tasks of every kind.

Each matching event records one `scheduled` run keyed
`event:<provider>:<occurrence>` in `trigger_key`. The run stores nothing else
about the event: the key names it, and runs are unique per key, so a repeated
event records nothing. The host owner claims the run on a later poll like a Run
now request (within `poll_seconds`, 15 s by default). When it fires,
`render_event_prompt` rebuilds the event from the key, a retry's from the key it
retries, and appends it to the task's prompt as a JSON line, with details the
owner can read then. A run whose task was paused, or lost its trigger, before
the claim is recorded as `skipped` (`trigger_inactive`); one claimed while the
`session_triggers` feature is off is skipped as `session_triggers_off`.

Event triggers need the database scheduler and the `session_triggers` feature;
the API rejects them otherwise and advertises `scheduled_task_session_triggers`
when it accepts them. A server without this code reads an event-triggered task as
an ordinary weekly automation whose prompt starts with the header: it runs the
task on its rule, and it can claim a waiting event run and send the prompt
without its event. So turn `session_triggers` on only once every server on the
database runs this release, and before rolling a server back, turn it off and
pause or delete the event-triggered automations.

### Session triggers

The `omnigent` provider ([session_triggers.py](session_triggers.py)) fires on
the server's own session events: `session.created`, `session.renamed`,
`session.archived`, `session.unarchived`, `turn.completed`,
`turn.failed`, `input.requested` (an approval or a question), `input.resolved`
and `comment.created`; and, when Factory runs, on project ticket activity:
`ticket.created`, `ticket.updated`, `ticket.ask` and `ticket.comment`.

```json
{"provider": "omnigent", "events": ["turn.completed", "ticket.ask"],
 "agent_ids": ["..."], "project_ids": ["..."], "session_ids": ["..."],
 "created_by_session_id": "...", "labels": {"k": "v"}, "title_contains": "deploy",
 "muted_session_ids": ["..."], "include_own_sessions": false}
```

- `muted_session_ids` drops routine events from those sessions;
  `input.requested`, `turn.failed` and `ticket.ask` (`UNMUTABLE_EVENTS`) always
  fire. `session_triggers` is read live from the feature flags, so turning it
  off stops recording at once.
- Ticket events come from `FactoryRuntime.on_ticket_events`, which runs on the
  replica that wrote the ticket. The worker reads the event at that position,
  maps its kind, and records a run for each matching task whose owner can read
  the project (`project_level`). A ticket event written by the task's own
  continued session is ignored unless `include_own_sessions` is set.
- At fire time the event must still be within the task's projects: the
  trigger's project filter and the project of the session the task continues are
  checked again against where the event's session or ticket is now. A session
  moved out, or a task rebound to another project's session, since the event was
  recorded ends the run `skipped` (`event_out_of_scope`) before any detail is read.
- At fire time `render_event_prompt` adds what the owner can read then: a
  session's title, live status, agent, project, parent, and the last error or
  the pending question; a ticket's title, stage, assignee, `needs-human` label,
  and who wrote the event and what it changed or asked. A session or project the
  owner cannot read is listed by ID only.

- The server queues each event where it happens; one background worker matches
  it and records runs, so matching and recording happen off the request path
  (only resolving a native session's harness is read there). Turning the
  feature off stops the worker before its next page of tasks and before each
  task's write. A run
  survives a replica restart once it is recorded; an event still queued when
  the replica stops is lost. A turn the runner drives ends at its
  `response.completed`. A native turn ends when its forwarder reports it
  (Claude's `Stop` hook, Codex's turn end), by the rule a sub-agent's return
  uses, including a confirmed completion after a previous turn's late failure.
  An idle edge alone (a transcript lull, PTY quiet, a stop) is not a turn end.
- Only sessions the owner holds a grant on (their own, or shared with them)
  fire; admin access and public sessions don't count. A sub-agent session is
  checked through its root.
- A task that continues a session filed in a project (or whose root is) hears
  only that project's sessions and tickets, whatever its trigger says. A
  project-scoped agent must also set `project_ids` to its own projects when it
  creates or edits a trigger. A sub-agent filed nowhere counts as its root's
  project.
- By default a task ignores the sessions it created or continues, and their
  sub-agents, so its own turns cannot trigger it again. Routine events from a
  session any event automation created or continues are ignored too, so two
  orchestrators cannot keep waking each other; `input.requested`, `turn.failed`
  and `ticket.ask` from such a session still fire.
- A task records a run only while it has fewer than 10 event runs from the last
  minute. The check reads at most the task's 20 newest runs of that minute through
  the scheduled-at index, and 20 runs of any kind in a minute count as over the cap.
  An event past the cap is dropped, and one `skipped` run (`rate_limited`) per
  minute records the drop.
- A task that continues one session sends each event's run into that session
  as it is claimed, also while the session is busy: a native CLI holds the
  message until its turn ends, and other harnesses take it into the running
  turn. Nothing batches events on the server.

## Run states and interruptions

These diagrams cover the database scheduler with the built-in executor. They show
how one run moves between states, and what happens when the server preparing it
dies, stalls, or loses its lease at each step.

### Run lifecycle

```mermaid
stateDiagram-v2
    direction TB

    [*] --> Due : schedule time reached
    [*] --> Pending : user clicks Run now

    Pending --> Pending : target changed, wait for new host's server
    Pending --> Skipped : task deleted before claim (task_deleted)
    state Claim <<choice>>
    Pending --> Claim : host owner claims

    Due --> NotClaimed : already claimed, or task changed
    NotClaimed --> [*]
    Due --> Claim : claim
    Claim --> Starting : run created with a startup lease

    state Starting {
        direction TB
        [*] --> Checks
        Checks : 1. Owner still exists, target supported,<br/>host online on this server (connected host only)
        Checks --> Session
        Session : 2. Create session and attach it to the run
        Session --> Grant
        Grant : 3. Give the owner access to the session
        Grant --> Connected
        Grant --> Managed
        Connected : 4a. Connected host - start runner,<br/>wait up to 30s for it, send prompt
        Managed : 4b. Managed sandbox - save prompt, start sandbox,<br/>wait up to 12 min for it to connect
    }

    Starting --> Running : prompt sent, or sandbox bound
    Starting --> Succeeded : prompt delivered into a continued session
    Starting --> Failed : known error, e.g. host_offline
    Starting --> Skipped : unsupported target
    Starting --> Recovering : lease expired

    Recovering --> Running : startup was handed off
    Recovering --> Succeeded : prompt delivered, turn already finished
    Recovering --> Failed : startup_expired
    Recovering --> Recovering : uncertain, retry later

    state Running {
        direction TB
        [*] --> Deliver
        Deliver : Managed sandbox only - the server holding the<br/>sandbox's connection starts the runner if needed<br/>and delivers the saved prompt
        Deliver --> Turn
        Turn : Agent turn in progress
    }

    Running --> Succeeded : session idle
    Running --> Failed : session failed, or runner gone (incomplete)

    Succeeded --> [*]
    Failed --> [*]
    Skipped --> [*]
```

- A claim creates the `starting` run with its startup lease and moves the task
  to its next time, or marks it `completed`, in one transaction. It does not
  apply if the occurrence was already claimed or the task changed.
- A heartbeat renews the lease every 30 seconds. If the server dies or stalls,
  renewals stop; after expiry the store rejects its writes and recovery decides.
  An unexpected executor error also leaves the run for recovery.
- Startup failures use the executor's `error_code`, such as `host_offline`,
  `launch_failed`, or `sandbox_registration_timeout`. Recovery uses
  `startup_expired`.
- Any idle edge records `succeeded`. A failed session records `failed`, including
  a saved prompt that could not be delivered. A runner gone past its liveness
  window is failed as `incomplete` when sessions are listed or stopped, and a run
  still `running` after 6 hours is failed as `incomplete` when the task's runs are
  read.

### When the server stops partway

Recovery starts within about one lease plus one poll after renewals stop
(about 2.5 minutes with the defaults). It runs on the server that owns the run's
host; with a single replica, that is the restarted server.

| Server stops… | Saved state | What happens next | Result |
| --- | --- | --- | --- |
| Before the claim commits | Nothing changed | The next poll claims the occurrence | Runs normally, just late |
| After the claim, before the session exists | Run is `starting`, no session | Recovery finds nothing was launched | `failed` (`startup_expired`); the occurrence runs again only if recovery reports it `unsent` and the task has a [retry](#retries) left |
| Connected host, session created, prompt not sent | Session without the prompt | Recovery finds no prompt, agent output, or active turn | `failed`; recovery never resends the prompt, and a runner already started on the host is left idle. If the result is `unsent`, a retry the task has left starts a new run |
| Connected host, prompt sent, `running` not recorded | Session has the prompt | Recovery reads the session | `running`, `succeeded` if the turn already ended, or `failed` if the session failed |
| Managed sandbox, prompt saved, sandbox still starting | Saved prompt, no host bound | Recovery waits `shutdown_drain_s` past the lease expiry, because a shutting-down server may still bind the sandbox | Bound in time: `running`, and the sandbox's server delivers the prompt. Otherwise: sandbox torn down, prompt failed, `failed` |
| Managed sandbox, launch already failed | Session startup marked failed | Recovery tears down any sandbox for the run | `failed` |
| Managed sandbox, after `running`, before the runner started | `running`, host bound, prompt pending | The server holding the sandbox's connection starts the runner and delivers the prompt | Normal `succeeded` or `failed` |
| Session deleted | Run points to a missing session | Recovery tears down the sandbox of a managed run | `failed` |
| Alive but stalled past the lease | Lease expired | Its late `running` or `failed` write is rejected, it stops local work, and recovery decides as above | As above |
| Executor raised unexpectedly | Run still `starting` | Logged as `interrupted`; recovery decides once the lease expires | As above |
| Mid-turn, after `running` | `running`, no lease | If the host reconnects, the turn ends normally. If the runner is gone, the run fails as `incomplete` when sessions are listed or stopped, or after 6 hours when the task's runs are read | `succeeded` or `failed` |
| Recovery cannot decide (database error, temporary identity error, timeout) | Unchanged | A later sweep checks again | Decided later |
| Owner authorization revoked | Unchanged | Recovery does not inspect or clean up; a sandbox is left to the provider's lifetime cap | `failed` |

### How recovery decides

When a startup's lease expires, recovery inspects what the run saved and chooses its
final status without resending the prompt, as shown below. `unsent` is a failure
with proof that the prompt never left its executor (see [Retries](#retries)). It
is saved as `failed` like the others, and is the only result a task's retries
act on.

```mermaid
flowchart TD
    A["Run's startup lease expired"] --> Own{"Does this server<br/>own the run's host?"}
    Own -- No --> Skip["Skip: the owner recovers it"]
    Own -- Yes --> L["Cancel any local startup for the run"]
    L --> Id{"Act as the task owner"}
    Id -- "authorization revoked" --> FX["failed, no cleanup"]
    Id -- "temporary error" --> U0["Check again on a later sweep"]
    Id -- ok --> B{"Session attached<br/>to the run?"}
    B -- No --> F1["unsent if the run's dispatch<br/>never began, else failed"]
    B -- Yes --> C{"Session still exists?"}
    C -- No --> T1["Tear down sandbox if managed"] --> F2["failed"]
    C -- Yes --> D{"Managed sandbox run?<br/>(from the run's host ID,<br/>not the task's current target)"}

    D -- "No, connected host" --> E{"Prompt or agent output<br/>in the transcript,<br/>or a turn active?"}
    E -- No --> F3["unsent if the run's dispatch<br/>never began, else failed;<br/>never resent"]
    E -- Yes --> O{"Session state"}

    D -- Yes --> G{"Launch already<br/>marked failed?"}
    G -- Yes --> T2["Tear down sandbox"] --> F4["unsent if the launch this run began here<br/>never bound its host and no move<br/>settled the failure; else failed"]
    G -- No --> H{"Host bound<br/>to the session?"}
    H -- Yes --> P{"Prompt still pending?"}
    P -- Yes --> R1["running"]
    P -- No --> O
    H -- No --> I{"Still starting on this server,<br/>or within shutdown_drain_s<br/>after the lease expired?"}
    I -- Yes --> U["Check again on a later sweep"]
    I -- No --> T3["Tear down sandbox,<br/>fail the saved prompt"] --> F5["unsent if the launch this run began here never<br/>bound its host, or this server has no record of<br/>that launch and the run's dispatch never began;<br/>else failed"]

    O -- "session failed" --> F6["failed"]
    O -- "idle, newest item is the agent's reply" --> S["succeeded"]
    O -- otherwise --> R2["running"]

    R1 & R2 & S & F1 & F2 & F3 & F4 & F5 & F6 & FX --> W{"Does the run still have<br/>the same expired lease?"}
    W -- Yes --> Done["Result recorded<br/>failed and unsent are saved as<br/>failed with startup_expired"]
    W -- No --> Gone["Already recorded elsewhere"]
```

### Behavior to review

These came from reading the code and have not been checked against a running
deployment:

- Any idle edge on a fired session records the run `succeeded`, including a user
  pressing Stop or a policy denying the prompt. This would overstate fire success.
- Recovery tears down only managed sandboxes. If a connected-host startup stops
  after launching the runner but before sending the prompt, the run fails and the
  idle runner stays on the host.
- `host_offline` means the host is not connected to this server. With several
  replicas, this relies on `owned_hosts` sending the run to the server that holds
  the host's connection.
- An interrupted occurrence is not retried. Recovery records `failed`, and the
  task waits for its next scheduled time.
- Each poll reads one page of pending Run now requests, so on a server with many
  pending requests for other replicas' hosts, a request can wait a few polls.

## Agent timers

`sys_timer_set` saves a timer of at least 120 seconds (`DURABLE_TIMER_MIN_SECONDS`) in
a top-level session as one hidden `kind="timer"` task whose ID is the `timer_id`,
through `POST /v1/sessions/{id}/timers`. `sys_timer_cancel` deletes it through
`DELETE /v1/sessions/{id}/timers/{timer_id}`. Both authorize the caller as a message
to the session would, and a cancel must come from the timer's own session and owner.
Saving needs the database scheduler and the default-off `session_timers` release
feature, which `/v1/info` reports; the automations gate doesn't hide these routes.
The runner keeps every other timer in its own memory and says so in the tool's
result: a shorter one, one on a server that doesn't save timers, and one in a
sub-agent's session or a side chat, which the route answers with `durable: false`
instead of saving. Enable the separate `session_loops` feature once all schedulers
sharing the database understand loop timers.

`/loop` is a non-critical convenience feature. Extra complexity and ongoing
overhead are not worth handling rare interruptions. Successfully armed loops
survive server and runner restarts using existing timer rows and conversation
labels. A candidate stays paused until the session names it, then becomes active.

See [loop tradeoffs](../../../docs/AUTOMATIONS.md) for the
accepted interruption cases and the recovery machinery they avoid. Successful
cleanup permanently disables loops on the source session, including after resume;
the successor starts with an empty slot.

After placement succeeds, clear/rewind attempts one superseded-label write before
redirecting. It logs and ignores cleanup errors, including in sessions without
loops. This still adds one best-effort database write; it adds no persisted
in-progress state or new reason to reject ordinary messages. If the move itself
fails, cleanup is not attempted and the existing loop can continue.

`/v1/info.session_loops` reports API support, and `session_loop_creation` reports
whether new loops are enabled. Cancellation remains available when creation is off.

- **Schedule.** `FREQ=SECONDLY;INTERVAL=<n>`, plus `COUNT=1` for a one-shot, with `n`
  the delay rounded up to whole seconds. Firings fall at `created_at + k * n`
  (`next_timer_time`), skipping missed ones, and timers are exempt from the automation
  minimum interval. A firing comes up to one poll (15 seconds by default) late.
- **Delivery.** The executor skips budgets, sharing and run labels, and sends the
  hidden (`is_meta`) wake, or a `/loop` timer's prompt as a visible message tagged
  `origin: "loop"`, through the continued-session dispatch, in the session's
  current permission mode. A session that was deleted, archived or closed, or that
  the owner can no longer send to, stops the timer (`timer_session_unavailable`). A
  `/loop` timer fires only while the session's shared loop label still names it;
  one the label no longer names, left behind when replacing or stopping it failed
  partway, retires itself instead (`loop_superseded`). So does every loop in a
  session whose successful `/clear` or `/rewind` recorded the best-effort cleanup
  mark. A tick can overlap the move before cleanup; cleanup failure leaves the old
  loop running until it is stopped manually.
  The wake meets the session's REQUEST-phase input policies first: a deny, or an ASK
  no one can answer, skips that firing (`timer_policy_denied`). A runner that can't
  be reached or declines the wake fails the firing (`launch_failed`), which is not
  retried.
- **Hosts.** The replica that owns a timer's saved host claims its firings. When the
  session has since moved to another host, or got one after the timer was saved, that
  replica records the firing `skipped` (`timer_host_moved`) without sending it, saves
  the session's host on the timer and makes it due a second later, so the replica
  that owns the new host claims it at its next poll. A one-shot reopens for that.
- **History.** A timer claims one firing at a time and keeps only its newest run. It
  never stamps `last_run_at`, and a spent one-shot is deleted. The automations list
  (unless `kind=all`) and the Inbox leave timers out, and PATCH, Run now, clone and
  sharing refuse them.
- **Limits.** A cancel can't stop a firing already claimed, and recovery marks an
  expired startup `failed` without resending. Every server on the database must read
  timer rows before the feature is turned on; turning it off stops new timers, while
  existing ones keep firing and can still be cancelled.

## Custom callbacks

A deployment can replace parts of the scheduler by passing
`ScheduledTaskDispatchHooks` to `create_app(scheduled_task_dispatch=...)`. Hooks
it leaves out use the defaults:

| Callback | What it does | Default |
| --- | --- | --- |
| `on_fire(task, lease)` | Starts the claimed run and records how startup ended. | The built-in executor |
| `on_expired(run)` | Inspects an interrupted startup, keeps delivered work, and cleans up abandoned resources. | The built-in executor |
| `owned_hosts(keys)` | Returns the host keys this replica owns, so it only starts or recovers that work. | Every key |
| `fire_identity(task)` | An async context manager the built-in executor enters to act as the task's owner, for example by assuming a stored delegation. | None |
| `dispatch_enabled()` | Whether this replica may dispatch. Checked at the start of each poll. See [Pausing dispatch](#pausing-dispatch). | Always on |
| `poll_interval()` | Seconds to wait before the next poll, read before each wait. Overrides `poll_seconds` without a restart. | `poll_seconds` |
| `fire_stagger()` | Seconds past its scheduled time over which a task's fire is spread, read at each poll. See [Fire stagger](#fire-stagger). | No stagger |
| `trigger_poll_settings(task)` | A trigger's poll interval, whether its trigger check is enabled, and its safety-net window. Read on every due trigger poll and each schedule computation. See [Trigger polling settings](#trigger-polling-settings). | The server configuration, then the feature flag |

Replace `on_fire` and `on_expired` together or not at all. `fire_identity` only
works with the built-in executor; a replacement executor acts as the owner itself.

Give each app its own scheduled-task store object. `create_app()` sets that
object's scheduling mode, so a shared object lets one app overwrite another's
mode. Separate objects can share a database, as long as every replica uses the
same mode.

### Trigger polling settings

A trigger's poll interval, its trigger check, and the check's safety-net window come from
three sources, in order: the deployment's `trigger_poll_settings(task)` hook, the server
configuration, and built-in defaults. The `trigger_mcp_check` feature flag is a prerequisite:
the check runs only while it is on, and `check_enabled` can only restrict it, so `False` opts a
trigger out while `True` never enables a check the flag has turned off. A deployment rolls out per
trigger by turning the feature on and answering `False` for the triggers not yet included. The server configuration keys are
`automation_trigger_server_poll_seconds` (default 120, clamped to 30 through 3600) and
`automation_trigger_check_max_skip_seconds` (default 3600, clamped to 300 through 86400, and
never below the poll interval). Both must be integers; any other value fails at startup. The hook
returns a `TriggerPollSettings`, whose fields are each optional: `None` leaves a field to the next
source. Its values are clamped the same way.

The hook runs on every due trigger poll and on each schedule computation, so it must be cheap:
serve it from a cached snapshot. It must not raise. A raising hook, or one that returns anything
other than `TriggerPollSettings`, is treated as unset for that call and logged once per poll
pass. Turning a trigger's check off through the hook, or turning the feature off, stops its pending check at the next poll,
and before its next runner call or label write.

A changed poll interval affects triggers whether or not their check is enabled. It does not change
the busy-check timings. The safety-net window is read when each due poll is decided, so a change
applies to the next poll.

### Host ownership

- A key is the occurrence's host ID, or, for a task with no host, the workspace ID
  as a decimal string. Host IDs are bare lowercase 32-character hex, the same
  string a host or sandbox sends as its routing key.
- A task that continues a session keys every run, its first included, by one
  host: its pinned connected host, or for a sandbox task a host ID derived from
  the task alone, so the replica holding that sandbox's connection runs it. A
  connected-host task without a pin is pinned to its session's host when the
  session is recorded or picked, so only its first run, before any session
  exists, keys by the workspace ID.
- The scheduler calls `owned_hosts` once per page of due tasks, of Run now
  requests, and of expired startups, listing each key once.
- If the call raises, or takes longer than `recovery_seconds` during recovery,
  this replica owns none of that page. Skipped due tasks are checked again on the
  next poll; skipped Run now requests and expired startups once their scan starts
  over.
- Polling waits for `owned_hosts`, so it must return quickly and respect
  cancellation.

### Pausing dispatch

When `dispatch_enabled()` returns false, a poll does nothing: it reads no tasks,
claims nothing and starts no recovery pass. Run now records the request but
leaves it pending. The loop keeps waking at the poll interval and resumes on the
first poll after the check returns true again.

- Tasks, runs and pending requests are kept. Startups already in progress keep
  renewing their leases and finish; a run left `starting` is recovered once
  dispatch resumes.
- When dispatch resumes, an overdue task runs once and then moves to its next
  future time, as after downtime. Pending Run now requests start on that poll or a
  later one.
- A check that raises is logged (`scheduled_task_operation_failed`, operation
  `dispatch_check`) and counts as off, so a failing flag lookup stops dispatch
  until a check succeeds.
- The routes stay available. To hide them too, also turn off
  [the automations gate](#turning-automations-off-for-some-callers).

The check runs once, at the start of each poll, and a poll that passed it is not
cut short: it can still claim due work and pending requests until it ends. So once
a server's check would return false or raise, the server claims nothing after the
poll then in progress ends. Its next poll starts one poll interval after that
(`poll_seconds`, 15 by default, or the current `poll_interval()` value), reads
the check and claims nothing. A check backed by a remote flag adds the time the
flag takes to reach the server. Work already claimed is not cut off:

| Work when dispatch turns off | What happens |
| --- | --- |
| Due occurrences, queued occurrences, retries, Run now requests | Not claimed; they wait and start on the first poll after the check returns true. |
| Startup in progress (`starting`) | Finishes and records its outcome; one interrupted meanwhile is recovered once dispatch resumes. |
| Running session | Keeps running its turn. |

A `poll_interval()` that raises, or returns a value that is not a positive
finite number, is logged and the scheduler waits `poll_seconds` instead.

### Fire stagger

Tasks scheduled for the same moment are otherwise all claimed by the first poll
after it, up to `max_startups` concurrent startups that each call the same
downstream services. With a `fire_stagger()` window above 0, each task gets a
deterministic offset in `[0, window)` derived from a stable hash of its ID, so
every replica agrees on it, and an occurrence is claimed only once
`next_run_at + offset` has passed.

- The window is clamped to half the gap to the following occurrence, so a
  short-interval task is never staggered past its next run.
- The occurrence's recorded time, the `next_run_at` advance and the trigger keys
  are unchanged: only the moment of claiming moves.
- An occurrence already later than its offset, after a restart for example, is
  claimed at the first poll.
- Only scheduled automations are staggered. Run now requests, retries and
  queued occurrences are pending runs and start at once. Reminders and session
  timers (`kind: "reminder"`, `kind: "timer"`) were asked for at one moment, and
  a trigger automation's next check is a poll the scheduler sets itself, so none
  of them is delayed.
- A deferred occurrence stays due for its window. Each server remembers when it
  becomes claimable, so later polls skip it without validating it, checking its
  ownership or searching its schedule again. The task as read at each poll still
  decides: one edited into a trigger automation, or a window turned off, is
  claimed at the next poll.
- The remembered deferrals save the schedule searches, not the reads: every poll
  still lists each deferred task as due, so a longer window means more repeated
  database reads. A server remembers 4,096 deferrals; past that, the oldest are
  searched again.
- A `fire_stagger()` that raises, or returns a value that is not a positive
  finite number, means no stagger for that poll.

### Writing an executor

- Use the existing `lease.run`; do not insert another run.
- Call `lease.check()` before each external action, and
  `lease.attach_session(id)` right after creating the session, so recovery can
  find it.
- Call `lease.finish("running")` once startup is safely handed off,
  `lease.finish("failed")` for a known failure after cleaning up, and
  `lease.finish("skipped")` for an intentional skip. Leave uncertain outcomes for
  recovery.
- If the prompt is saved for later delivery, a safe handoff needs both the saved
  prompt and a stored host binding that lets the host's server continue delivery.
  Submitting a sandbox-create request alone is not enough.
- Recheck the owner's authorization: a valid lease is not permission to act as
  that user.

The scheduler itself never provisions sandboxes or delivers prompts; that is the
executor's job.

### Writing a recovery callback

`on_expired(run)` returns one of these:

| Result | Meaning |
| --- | --- |
| `"running"` | Startup was handed off; keep the work. |
| `"succeeded"` | The prompt was delivered and the turn already finished. Recovery records this itself, because the turn-completion hook only updates `running` runs. |
| `"failed"` | Startup cannot continue, and cleanup is done. |
| `"unsent"` | As `"failed"`, and the prompt provably never reached the agent. It is recorded as `failed`, and the task's [retries](#retries) may start the run again. Return `"failed"` when unsure. |
| `None`, or an exception | The outcome or cleanup is unclear; check again on a later pass. |

- The store accepts the result only if the run still has the same expired lease.
- Two replicas can still call the callback for the same run, so cleanup must be
  safe to repeat and to run at the same time.
- Lease checks use server clocks, which must stay in sync.
- Callbacks must respect cancellation and do all their work inside the awaited
  call. Cancelling cannot undo an external request that was already accepted.

## Configuration

These are the defaults, set in the server YAML configuration:

```yaml
scheduled_task_scheduler:
  startup_retry_seconds: 30  # Wait before retrying a failed scheduler start, in either mode
  poll_seconds: 15       # Time between checks for due tasks and expired startups
  renewal_seconds: 30    # Time between startup heartbeats
  lease_seconds: 120     # How long a lease lasts after each renewal
  recovery_seconds: 30   # Time limit for inspecting and recovering one run
  batch_size: 100        # Most rows read in one database page
  max_startups: 100      # Startups in progress per server (not running agent turns)
```

- Leave out the section, or any setting, to use the default.
- The CLI reads the file passed with `omnigent server -c path/to/config.yaml`.
  Otherwise `create_app()` reads `server_config` if a wrapper passes it, or the
  file named by `OMNIGENT_CONFIG`. A wrapper can also pass
  `scheduled_task_scheduler_config=ScheduledTaskSchedulerConfig(...)` to replace
  the YAML settings.
- Settings are read at startup; the `poll_interval` hook can change the poll
  interval while running. Values must be positive and finite, lease seconds
  and capacities must be whole numbers, and `renewal_seconds` must be less than
  `lease_seconds`.
- With the flag on, an invalid setting stops the server from starting. With the
  flag off, only `startup_retry_seconds` is read and checked.

## Turning automations off for some callers

A deployment can pass `create_app(automations=...)`: a bool, or a zero-arg
callable checked on each request, for example a per-workspace flag. When it is
off for a request, every `/v1/scheduled-tasks` route returns 404, including the
agent tools that call them, and `GET /v1/info` reports `automations_enabled`
false so clients can hide the feature. A callable that raises counts as off.
Omitting it enables automations.

The routes that pause and delete a task are behind the gate too, so the shared
fire path, which both schedulers use, also checks the gate as each run starts. In
the built-in executor it runs as the owner, inside `fire_identity` when one is
given and the owner's account and host scope, before any session is created. The
legacy scheduler runs it in the owner's account and host scope only; any request
there is a copy of the owner's call that set up the run, or none after a restart.
A callable that reads the caller from a request must therefore also work in those
scopes.

While the gate is off for the owner, a run of an automation or reminder that gets
as far as the check is recorded as `skipped` (`automations_disabled`), whether it
is a scheduled occurrence, a queued one, a retry or a Run now request. The task
keeps its state, and its later occurrences run once the gate is on for its owner
again. A skipped occurrence is not repeated, so a one-time task completed by its
claim stays completed. Agent timers, proactive tasks and Factory managers have
their own gates and are not checked. A custom `on_fire` must check the gate
itself.

## Sub-hour schedule rollout

API validation and both schedulers always support the ten-minute minimum above.
`/v1/info` reports the fixed `scheduled_task_subhour` capability, and
`scheduled_task_subhour_new_sandbox` for new sandbox sessions, so newer clients
retain the hourly floor on older servers. The custom UI also needs `automations_v2`.

Upgrade scheduler replicas before API replicas begin accepting sub-hour schedules,
and avoid routing writes across mixed API versions during the rollout. Older API
replicas reject short schedules; older schedulers can pause them as invalid.
Keep the existing scheduler mode unchanged during the version upgrade.

Updates validate a proposed recurrence outside the database transaction, then
compare the saved recurrence, session mode and target under the task row lock.
A concurrent change returns HTTP 409 without applying any fields; reload and
revalidate before retrying. Metadata-only writes do not revalidate saved cadences.

Before rolling binaries back to a version with the hourly-only parser, stop
accepting sub-hour schedules, pause them and change their recurrence to hourly
or slower (or delete them). Rolling back to a version that still needs an hour
for new sandbox sessions needs the same for those automations only. An old scheduler can durably pause unsupported rules
and clear `next_run_at`, even before its host-ownership filter. Restoring the new
binary does not automatically resume tasks paused by an old scheduler.

## Switching schedulers

**Turning it on.** It is on by default, so upgrading from a release where it was
off switches schedulers; elsewhere, remove `-automations_v2` from
`OMNIGENT_FEATURES` (or add `automations_v2`). Either way, restart all scheduler
replicas together. The app needs a store that supports persistent dispatch.
Without `scheduled_task_dispatch`, it uses the built-in executor and owns every
host, which suits a single replica. A deployment with several replicas passes its
own `owned_hosts`. A deployment that can't do this yet, such as one on Cloudflare
D1 (below), sets `OMNIGENT_FEATURES=-automations_v2` before upgrading.

**Turning it off.**

1. Stop new startups, and let existing ones finish or be recovered.
2. Set `OMNIGENT_FEATURES=-automations_v2` and restart all replicas.

On startup, legacy mode clears saved `next_run_at` values before creating its
timers, and records pending Run now requests as `skipped` (`dispatch_disabled`).
Clearing the saved times stops a later switch back from replaying occurrences the
timers already handled. Task definitions, run history, and running agent sessions
are kept.

**Mixed modes.** Every replica sharing a database must use the same mode, because
legacy timers do not claim occurrences. Changing the environment of a running
server does not switch its scheduler. The flag is shown in `/v1/info`;
per-workspace access controls are separate.

**Databases.** The store supports PostgreSQL, MySQL, CockroachDB, and SQLite.
Cloudflare D1 cannot run the transaction that creates a run and moves the schedule
together.

### Startup and shutdown details

- If clearing the saved times or starting the scheduler fails, the server retries
  after `startup_retry_seconds`, in either mode. Persistent startup normally only
  launches the polling loop; database errors inside the loop retry after
  `poll_seconds`.
- Legacy timers become available to routes after the saved times are cleared, and
  before tasks are loaded. Changes made during loading win over what was loaded. A
  failed load clears any timers it created before retrying.
- In persistent mode, task routes return saved `next_run_at` values even when the
  scheduler is not running.
- Database reads and cursor resets run off the event loop.
- Shutdown stops scheduling before the sandbox reaper, and waits for a running
  cursor reset, so a slow database write can delay shutdown. It does not wait for
  a pending legacy task read: that thread may hold a connection until its query
  finishes, but its result can no longer create timers. Process exit may still
  wait for the thread pool, so set database and driver timeouts to bound it.

## Debug-log events

Persistent dispatch (`automations_v2`) writes structured `debug_event` records to
normal server logs and, when enabled, the shared debug-log table. Delivery and
startup results, including failures, are INFO events: dashboards need INFO
capture. The sink is best-effort, so missing events are not proof that a prompt
was never sent.

Run events carry `task_id`, `run_id`, `task_workspace_id`, `scheduled_at`, and
`trigger_key`. Due-occurrence observations, claim attempts, and skipped claims have no run ID. Use
`(task_workspace_id, task_id, trigger_key)` for occurrence identity: manual runs
can share a timestamp with a scheduled run without being duplicates. A retry's key
is its occurrence's key behind `retry:<attempt>:`; strip that prefix to count an
occurrence together with its retries.

The executor scopes ordinary server logs and child tasks with occurrence IDs,
`target`, and `session_mode`. Managed startup inputs persist these fields in
`startup_options` and restore them on the delivering replica, including after a
restart. They are not forwarded as prompt content. Host launch frames and runner HTTP requests carry the same context. The host
scopes launch logs and the runner scopes request logs; shared clients stamp each
request separately, and interactive requests clear the occurrence fields. Buffered inputs
retain their own occurrence (or explicit absence) through queue drains and sign-in
retries. Telemetry does not change live steering or SDK queue coalescing. An
interactive correction can still steer an active automation turn. Ordinary execution
logs retain the initiating turn's context. A batch combining different input
contexts has no single turn occurrence. These logs do not divide model output or
execution cost among inputs.
Session-wide relays and prompt/sign-in watchers clear occurrence context. Host
exit watchers retain launch attribution only for confirmed pre-connect failures. No
process-wide run ID is installed: continued sessions can serve multiple runs and
interactive turns. Unrelated host heartbeats and process-lifecycle logs still
join by host, runner, or session ID. Legacy timers and saved inputs created before this instrumentation do
not have the new delivery correlation.

| Event | Logged when | Extra attributes |
| --- | --- | --- |
| `scheduled_run_occurrence_observed` | A replica reads a due occurrence, before schedule validation or host ownership lookup. Repeated polls are suppressed by a per-replica LRU cache of 4,096 tasks. May repeat across replicas, restarts, or cache eviction. | `target`, `observed_at`, `rrule`, `timezone`, `schedule_anchor` |
| `scheduled_run_claim_attempted` | The owning replica tries a due schedule occurrence, before the DB claim. May repeat on later polls. | `target` |
| `scheduled_run_claimed` | A due occurrence or Run now request was claimed. | `target`, `host_id`, `claim_delay_seconds` |
| `scheduled_run_claim_skipped` | The occurrence was already claimed, or the task changed, paused, or was deleted. | `target` |
| `scheduled_run_session_created` | A new session was created, before owner grants and host/sandbox startup. Continued-session sends do not emit this event. | `session_id`, `session_delay_seconds` |
| `scheduled_run_session_attached` | The executor attached or replaced its session. | `target`, `session_delay_seconds` |
| `scheduled_run_startup_ended` | Startup ended on its executing server. | `target`, `outcome`, `error_code`, known `failure_stage`, `startup_delay_seconds` |
| `scheduled_run_prompt_dispatch_started` | The server begins a direct send or processes a saved input through normal dispatch. A competing saved-input worker may lose the claim and send nothing. | `session_id`, `dispatch_id`, saved `input_id` when applicable |
| `scheduled_run_prompt_sent` | Dispatch returned explicit runner acceptance, before saved-input housekeeping. Failures inside dispatch after acceptance can suppress this event (see below). Handled native startup refusals do not count. | `session_id`, `dispatch_id`, `input_id` when saved, `prompt_delay_seconds`, `target`, `session_mode` |
| `scheduled_run_prompt_not_accepted` | Direct dispatch returns a handled refusal. Logs the non-delivery without raising or changing the existing run-status flow. | `session_id`, `dispatch_id`, `failure_stage=prompt_send`, `outcome=not_sent` |
| `scheduled_run_stage_started` | A fire enters a new stage, before potentially blocking/failing work. Consecutive nested entries into the same stage are suppressed per run. Gives the last observed boundary when a process dies. | `fire_stage` |
| `scheduled_run_stage_failed` | Runner startup, prompt dispatch, managed launch, or post-delivery bookkeeping failed. | `failure_stage`, `exception_type` or `error_code`; saved-input failures also include `input_id`, `dispatch_id`, `outcome` |
| `scheduled_run_stage_interrupted` | A direct runner startup or prompt send was cancelled. | `failure_stage`, `outcome=uncertain` |
| `scheduled_run_prompt_dispatch_interrupted` | A saved-input delivery was cancelled. | `input_id`, `dispatch_id`, `outcome` |
| `scheduled_run_recovered` | Recovery inspected an expired startup. | `outcome` |
| `scheduled_task_operation_failed` | An operation failed and will be retried. | `operation`; a single-occurrence claim failure also includes occurrence identity and `failure_stage=claim` |

`session_id` is a top-level log field; other dimensions are attributes. Attribute
values in the sink are strings; cast delays before computing percentiles.

`prompt_sent` observes a successful dispatch return, which includes work after
runner acceptance. If that work fails (for example, publishing input consumption
or writing a smart-routing label), the prompt may already be running without a
`prompt_sent` event. Direct delivery records a `prompt_send` stage failure;
saved-input delivery reports `outcome=uncertain`. Existing exception propagation,
run statuses, and retry behavior remain unchanged. Thus accepted-delivery counts
are a lower bound, and missing sent events cannot establish non-delivery or zero
duplicates. Delivery latency also includes dispatch bookkeeping time. Correlate
`turn_dispatched` or `native_input_forward_finished` and runner records when
investigating these cases; they do not replace a durable delivery ledger.

`startup_ended` outcomes are `running`, `succeeded` (continued-session delivery),
`failed`, or `skipped`; unresolved startup paths report `lease_lost`,
`interrupted`, `unfinished`, or `cancelled`. `recovered` outcomes are `running`,
`succeeded`, `failed`, `uncertain`, `superseded`, `timeout`, or `error`.

`scheduled_task_operation_failed.operation` is `poll`, `initialize`, `claim`,
`recovery`, `cleanup`, `lease_renewal`, or `dispatch_check`. Claim failures and
single-task initialization failures include `task_id` and `task_workspace_id`; failed scans
and ownership lookups have neither.

Scheduler claim, session-attachment, and startup delays measure from the scheduled
time to when recording the step was requested, excluding the corresponding
database write time. The newer prompt-delivery delay measures the successful
dispatch return described above. A startup cancelled before its first step emits
no `startup_ended`; recovery records its outcome later.

Startup and delivery are separate boundaries. A managed startup ends when the
sandbox binds, before its prompt is sent. The older `prompt_delay_seconds` field
on `startup_ended` remains for compatibility; it measures that startup boundary.
Use **only `scheduled_run_prompt_sent.prompt_delay_seconds`** for time to prompt.
A sent prompt can still fail during agent execution; native runner acceptance
also precedes the harness's transcript receipt.

Saved-input failure/interruption outcomes distinguish `not_sent` (no dispatch
claim), `uncertain` (claimed but dispatch did not return success), and `sent`
(dispatch succeeded, subsequent bookkeeping failed or was interrupted). A claim
alone is never reported as successful delivery. Interrupted work is not retried
by this telemetry.

Known startup error codes identify owner identity/grant, session creation/record,
sandbox creation/registration, and runner startup failures. Direct runner-start
and prompt-send exceptions have separate stage events even though the persisted
run still uses `launch_failed`. Saved-input failures distinguish `owner_authorization`, `input_validation`,
`input_policy`, `runner_start`, `prompt_prepare`, `input_claim`, `prompt_send`, and
`post_delivery`. Startup failures also identify host/session/budget validation.
For a crash, inspect the last `stage_started` (or `sandbox_launch_stage`) for the
run. It is the last observed boundary, not proof of the exact crash location;
`startup_expired` remains explicitly unknown when recovery has no such evidence.

| Metric | How to calculate it |
| --- | --- |
| Observed fire success | Distinct occurrence keys with `prompt_sent` divided by distinct observed schedule keys from `occurrence_observed`/`claim_attempted`/`claimed`, excluding intentionally skipped occurrences. Due observations retain visibility of ownership and validation failures; claim attempts retain DB claim failures that created no run. Filter `trigger_key` to `schedule:` for scheduled-only metrics, after stripping a `retry:<attempt>:` prefix so an occurrence that succeeded on a retry counts as a success; report manual runs separately. |
| Duplicate fires | Occurrences with more than one distinct `run_id` in `prompt_sent`. Failed attempts with no accepted prompt do not count as duplicate fires. |
| Duplicate sends | Occurrences with more than one distinct `dispatch_id` in `prompt_sent`, after deduplicating ingested rows by `log_id`. This also detects repeated delivery within one run; duplicate claims remain separately protected by the DB constraint. |
| Session creation count | Count distinct `session_id` values on `session_created`, grouped by occurrence or run. Useful for diagnosing repeated creation; a created session does not prove a prompt was sent. |
| Fire delay | p90 of `session_created.session_delay_seconds`, before owner grants or sandbox boot. The older `session_attached` delay remains for compatibility. Continued-session runs do not create another session. |
| Time to prompt | p90 of `prompt_sent.prompt_delay_seconds`, split by `target` and optionally `session_mode`. Includes sandbox boot and runner readiness. |
| Fires per day and target split | Distinct delivered run IDs by `target`; use `claimed` for attempted fires. Active tasks and distinct active owners come from `scheduled_tasks`. |

The due-observation schedule snapshot can reconstruct recurrence times between
`scheduled_at` and `observed_at`, including intervals the scheduler skips during
delay. Deduplicate by occurrence and exclude known outage windows from separate
availability telemetry. This remains a best-effort observation stream, not a
durable ledger: no logs can count an occurrence whose schedule was never
observed, or recover records dropped by the sink.
Recovery evidence and transcripts can help investigate missing delivery events,
but `recovered=running` alone is not a replacement for a prompt-sent event.

Startup results are emitted after the DB write commits, including writes whose
callers were cancelled. Recovery can log `timeout` and later a committed result,
and can log `uncertain` on multiple passes. Shutdown can drop pending log writes.

To verify in a deployment with INFO capture, trigger a pinned-host automation and
a sandbox automation, then filter the debug table by `attributes['run_id']`.
Check that the sandbox's `startup_ended` can precede `prompt_sent`, and that only
`prompt_sent` reports delivery latency. Repeat with a continued-session automation,
then a refused input: continuation should emit a sent event; refusal should emit
a stage failure (raised errors) or `prompt_not_accepted` (handled direct refusal),
with no sent event for that dispatch. Handled native refusals preserve the
existing normal-return path and session failure persistence; telemetry does not
force a new scheduled-run status. The automated restart and
competing-worker scenarios live in `test_managed_startup_inputs.py`.

### Adoption and creation funnel

`scheduled_task_created` is an INFO server event emitted after task persistence,
for UI, API, and agent-tool creates. Its top-level `user_id` is the authenticated
owner (`local` for auth-disabled servers); attributes are `task_id`,
`task_workspace_id`, `creation_source` (`ui`, `agent`, or `api`), `template_id`,
`kind` (`automation` or `reminder`), `target`, `session_mode`, and `mcp_services`
(the sorted, comma-joined registry service IDs every run starts with; empty for
none, and `other` for a value outside the registry ID format). `template_id` is `none` for agent and API creates, which have no
template, and `unknown` for an unrecognized or missing UI template. Rejected creates emit no creation event. As with
run logs, delivery is best-effort; reconcile current inventory against the store.

Requests without a recognized source header are classified as `api`, including
older web and agent clients. During a mixed-version rollout, `creation_source`
therefore does not precisely distinguish direct API usage from those clients.

UI events use the host-provided `OmnigentHostConfig.analytics` sink:

| Metric | Measurement |
| --- | --- |
| Feature visitors | Distinct host-identified users on `page_view` with `pageId=tasks`, `tasks.templates`, or `tasks.detail`. |
| Users creating automations | Distinct `(task_workspace_id, user_id)` on `scheduled_task_created` with `kind=automation` in the reporting window; `sys_reminder_set` reminders log `kind=reminder`. |
| Automations created per person | Distinct `task_id` per owner on `scheduled_task_created`, including tasks later deleted while events remain retained. |
| Active tasks and active owners | Use `scheduled_tasks` filtered to `state=active`; group by workspace and owner. This is a current snapshot, not historical daily activity. |
| Template selections | `click` with `componentId=tasks.template.<id>`, from both the empty-state preview and Templates tab. |
| Successful template use | `scheduled_task_created` grouped by `template_id`; distinct owners gives template users. |
| UI creation attempts, successes, failures, latency | `interactionKind=create_scheduled_task`: `phase=start`, then `phase=complete` with `status=success` or `failure` and duration. `name` is the template ID. |
| UI / agent / API share | `scheduled_task_created` grouped by `creation_source`. |

Template IDs are bounded: `custom`, `jira`, `slack`, `github`, `linear`, `pagerduty`,
`google_calendar`,
`follow-up-monitor`, `pr-sweep`, `news-digest`, or server-side `unknown` for
unattributed/older clients. The current gallery offers Jira, Slack, GitHub, Linear, PagerDuty, and Google Calendar;
the three retired suggestion IDs remain accepted for older clients. Attribution records the selected template even if
its prompt is edited. No task name, prompt, Jira query, channel, or repository
text is recorded in these events. Attribution headers are diagnostic client claims;
they never determine ownership or authorization.

The host sink supplies user/workspace identity for UI analytics. Without that
sink (for example standalone web), UI events are no-ops; server creation logging
still works when INFO capture is enabled. A browser failure can follow a
committed server creation if the response is lost: use server task IDs for
creation counts, and UI outcomes for the browser funnel. Do not add both streams
together. Page visits, creators, and owners of active tasks answer different
questions; report them separately. Existing owners are not retroactively
counted as new creators.

To verify, configure a host analytics capture, visit Automations and its Templates
tab, create one custom task and one template task, then cancel another form.
Expect page views, one template click per selection, successful creation
interactions and one server creation event per saved task, and no creation event
for the cancelled form. Check task ID and owner against the store; delete the
probe tasks afterward. Run `tests/server/integration/test_scheduled_tasks_routes.py`
and `web/src/lib/scheduledTasksApi.test.ts` for rejected-create and attribution
coverage.

## Code

- [dispatch_scheduler.py](dispatch_scheduler.py): polling, heartbeats, and
  recovery.
- [fire.py](fire.py): the fire steps shared by both schedulers, and the built-in
  executor.
- [schedule.py](schedule.py): occurrence times and identities.
- [The store](../../stores/scheduled_task_store/sqlalchemy_store.py): the atomic
  database operations.
- [config.py](config.py): timing and capacity settings.
