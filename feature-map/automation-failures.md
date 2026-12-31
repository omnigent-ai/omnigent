# Automation failure visibility

Automations show a red warning beside the name when their latest run failed,
including paused automations. Inbox surfaces the latest failed run without a
session, and a failure the run's agent reported with `sys_scheduled_run_report`.
Another failure that started a session shows on that session's sidebar row and
Kanban card instead.

## Sub-features

- `card-warning`: latest failed runs show a red warning with “Last run failed”.
- `paused-warning`: pausing a failed automation preserves its warning.
- `host-offline-label`: a repeating automation whose latest run was skipped because its
  host was offline shows a neutral “Host offline” label, not the warning.
- `source-session-missing`: an automation created from a session whose copy is gone fails
  its run with `source_session_missing` and pauses itself.
- `workflow-missing`: an automation that runs a saved workflow its owner can no longer run
  fails its run with `workflow_missing` and pauses itself.
- `inbox-failure`: Inbox All shows the automation name, time and failure reason.
- `session-deduplication`: a failure linked to a session creates no automation Inbox item,
  even when the session is already read or outside the loaded session pages, unless the
  run's agent reported it blocked or failed with `sys_scheduled_run_report`; that item shows
  the agent's one-line reason.
- `continued-session-limit`: a run that continues an existing session ends when its prompt
  is delivered, so its agent can't report it; the tool returns
  `continued_session_not_supported`.
- `read-state`: Mark as read dismisses that occurrence in this browser, including after reload;
  a new failed run can surface again. Reading does not clear the automation's warning.
- `pagination`: Check more automations examines another page, including after an empty page.
- `loading-error-empty`: loading and retry states distinguish unavailable data from no failures.
- `failures-tabs`: what broke, grouped by cause. The Automations tab covers the last 24
  hours or 7 days: failed runs, even after a later success, and the failed or waiting
  sessions an automation started or continues. A ticket board's tab lists its tickets that
  wait on the user or are stuck. Neither uses Inbox read state.
- `failure-review`: Review opens a prefilled new-session draft asking for a
  read-only investigation. Nothing is sent until the user sends the draft.

## How to get to it (user POV)

- **Failures:** with `failures_tabs` enabled, choose Failures on the Automations page or
  beside Board on a project's ticket board.
- **Automations:** open Automations from the sidebar. Failed active and paused
  cards show the warning. With the detail page enabled, open the card for run history.
- **Inbox:** open Inbox from the sidebar or visit `/inbox`. Expand an Automation
  failed item, then choose Open automation or Mark as read. Agent-posted
  suggestion items offer a split Dismiss control: **Dismiss** closes the item
  right away, and **More dismiss options** opens a menu of dismissal reasons.
  An action with `target: "source_session"` is a reply: the card lists its prompt
  under "Sent as your message to <session>" before any click, and the button sends
  that prompt to the posting session without leaving the Inbox. The item closes and
  a "Sent to <session>" toast shows only after the send is accepted. A failed send
  keeps the card with the reason (including a send the session rejects); if only
  closing the item fails, retrying the button retries the close and never resends,
  even after leaving the Inbox or reloading the page (the delivery is kept in
  browser storage, per device). The server refuses reply prompts that a harness
  would run as a command (`!`, `/`, `exit`), and refuses `source_session` on
  Omni Advisor items, whose session is hidden. Other actions open the
  new-session composer.
  These automation-failure suggestions appear in
  All, and do not appear in Awaiting response or, where the server
  offers Omni Advisor, in its Omni Advisor filter, which lists only that agent's
  suggestions.
- **Inbox header:** Mark all as read sits on the All tab and, on the Omni
  Advisor tab, works on that agent's suggestions only. On All it dismisses
  every listed failure along with the tab's other unread items. Agent-posted
  suggestions the server can dismiss in batches are closed too — unread and
  read-but-open alike, and they leave the list; on older servers the unread
  ones are marked read and stay listed.
- **Command palette:** open Search or press Cmd+K (Mac) / Ctrl+K (Linux/Windows),
  then choose Go to Inbox or Go to Automations.
- **Narrow screens / embedded UI:** the same Automations and Inbox pages are
  reachable through the app navigation; links respect the embedding mount path.

## Driving it with the repro environment

Preconditions: build this checkout's frontend. Use an isolated test server with
no connected host so Run now fails naturally without touching a real host.

- **Automations and Inbox, detail page enabled — own environment:**
  `tests/e2e_ui/scheduled/test_scheduled_task_detail_page.py` opens a task,
  runs it without a host in desktop and narrow viewports, verifies the failed history, active and paused warnings,
  opens Inbox through the command palette, follows the failure entry, checks
  dismissal across reload, then returns via Go to Automations to confirm the warning remains. Run directly with
  `--ui-skip-build --video=on --screenshot=on` and an evidence directory outside
  the repository.
- **Command palette:** in the same browser journey, choose Go to Inbox and verify
  the failed automation appears. After marking it read and reloading, choose
  Go to Automations and verify the card still warns. Repeat at a narrow width.
- **Legacy detail-disabled cards and navigation:** component checks in
  `web/src/components/scheduled/ScheduledTaskRow.test.tsx` and
  `web/src/pages/InboxPage.test.tsx` verify the warning and Open automation fallback.
- **Inbox header:** `web/src/pages/InboxPage.test.tsx` checks that Mark all as
  read dismisses a listed failure with the other unread kinds and is hidden on
  Awaiting response.
- **Embedded layouts:** on an isolated embedding, verify Open automation stays
  within its mount path; report separately when no managed deployment is available.
- **Ownership and duplicate suppression:**
  `tests/stores/test_scheduled_task_store.py` and
  `tests/server/integration/test_scheduled_tasks_routes.py` exercise owner/workspace
  isolation, account generations, pagination and linked-session exclusion.
- **Read-state, older servers, loading and paging:**
  `web/src/hooks/useAutomationInbox.test.tsx`,
  `web/src/hooks/useSeenAutomationFailures.test.ts` and
  `web/src/pages/InboxPage.test.tsx` exercise these states without a live service.

## Gotchas

- Inbox groups by automation and reflects its latest run; this is not a durable
  alert for every historical failure. A later run replaces the previous item.
  Full run history remains on the automation detail page when enabled.
- The feed examines 50 owned automations per page, newest-created first. The
  Inbox badge counts unread failures in loaded pages and adds a “+” while older
  automations remain unchecked (just “+” when none are loaded). Use Check more
  automations to inspect older jobs; an empty page can still have a continuation.
  Where Omni Advisor is on, the badge also counts its unread suggestions from
  the server's total; that total stops at 100, and the badge then shows “100+”
  and describes itself as at least that many.
- Opening Inbox refreshes the feed. The app-wide summary refreshes every five
  minutes while mounted; the Automations list retains its existing polling.
- Read state is browser-local and scoped to server, mount path and user. It keeps
  the latest 1,000 dismissed run IDs; older dismissed failures may reappear after
  eviction. Embeddings without a stable backend identity use memory only.
- Mark as read acknowledges the notification; it does not rerun the task or
  change run history. No host restart or OS/email alert is added.
- An automation with [Retries](./automation-templates.md) on starts a failed
  startup again by itself. While a retry waits it is the latest run, so the
  warning and Inbox item appear once the retries run out, or when a waiting
  retry is dropped because the automation was paused or its retries turned off.
- A repeating automation's scheduled run whose host is offline, or that finds none
  of its owner's hosts online, is skipped, not failed: the card shows a neutral
  “Host offline” label instead of the warning, and Inbox lists nothing. The next slot
  after the host reconnects runs as usual. A one-time automation and Run now still
  fail.
- An occurrence skipped because the previous run was still going is the latest
  run. If that previous run fails afterwards, the list shows the skip, with no
  warning or Inbox item; the failure is in the run history.
- The Failures tabs check the newest 500 failed runs, 300 sessions and 300 tickets, and say
  so when they stop there. On a board the user doesn't own, a stopped agent's ticket keeps a
  general reason.
- Older servers without the failure-feed capability retain the existing Inbox.
